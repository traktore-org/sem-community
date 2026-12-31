"""Pure-dispatch actuate_battery(decision, adapter) (Group B Step 4).

Mirrors :func:`actuate` for chargers. Each :class:`BatteryIntent`
maps to exactly one :class:`BatteryControlAdapter` method. No
branches on brand — the adapter does that.

Idempotency: the adapter's ``last_intent`` field lets callers
short-circuit duplicate calls. The actuator itself always
dispatches; the adapter de-dups (e.g. consecutive same-watts
LIMIT_DISCHARGE calls become one HA service call).
"""
from __future__ import annotations

import logging
import time
from typing import TYPE_CHECKING, Any, cast

from . import reason_codes as RC
from .charger_types import BatteryIntent, rewrite
from .decision_log import (
    KIND_BATTERY, NO_CHARGE_VERB, NO_LIMIT_VERB, NO_SALE_VERB, log_of,
    note_command, record_battery)
from .power_control import (
    SIGN_NO_MINUS, SIGN_NO_PLUS, entity_max_watts, prepare_power_setpoint)
from ..utils.log_gate import log_on_change

if TYPE_CHECKING:  # pragma: no cover
    from .battery_adapters.base import BatteryControlAdapter
    from .charger_types import BatteryDecision
    from homeassistant.core import HomeAssistant
    from .decision_log import DecisionLog

_LOGGER = logging.getLogger(__name__)


def _observe(decision: "BatteryDecision", controller: Any = None,
             action: "str | None" = None) -> None:
    """OBSERVER mode = the layer-3 intercept for batteries, in one place.

    ``decide_battery`` already ran live; this seam records and logs the
    command it WOULD dispatch and calls no adapter method. The watts are
    read off the field the intent actually uses, so the shadow says what
    the inverter would have been told. (#1427) ``action`` names what goes
    out when that is not the intent: :data:`NO_LIMIT_VERB` (#1569:
    :data:`NO_SALE_VERB`, :data:`NO_CHARGE_VERB`), with no watts.
    """
    watts = 0.0 if action else {
        BatteryIntent.FORCE_CHARGE: decision.charge_power_w,
        BatteryIntent.FORCE_DISCHARGE: decision.discharge_power_w,
        BatteryIntent.LIMIT_DISCHARGE: decision.discharge_limit_w,
    }.get(decision.intent, 0.0)
    action = action or decision.intent.value
    # (#1530) the roster's row through the one record. The log's row of the
    # same ``decision`` is written by ``record_battery`` just before (see
    # ``_would``): the standing row re-published here has none.
    note_command(
        controller, kind=KIND_BATTERY, device_id=str(decision.battery_id),
        verb=action, text=decision.reason, observer=True, sends=False,
        would=dict(
            key=f"battery:{decision.battery_id}",
            name=str(decision.battery_id),
            action=action,
            power_w=float(watts or 0.0),
            kind="battery",
            # (#1427) the row's own reason; the card reads it first
            reason_code=getattr(decision, "reason_code", "") or None,
        ))
    log_on_change(   # (#762) transition-gated
        _LOGGER, f"observer:battery:{decision.battery_id}", logging.INFO,
        "OBSERVER · WOULD %s %s @ %.0fW — %s",
        action.upper(), decision.battery_id,
        float(watts or 0.0), decision.reason,
    )


def unsent_why(decision: "BatteryDecision", adapter: BatteryControlAdapter,
               limit_w: float = 0.0) -> "str | None":
    """(#1427) Why ``adapter`` sends nothing for this decision, or None.

    One rule for the live branches and for watch-only, so no row says SEM
    acts on a battery it cannot act on. A limit asks the adapter
    (``discharge_limit_gap``: no limit entity, a select that cannot cap,
    percent with no base, a brand with none) for ``limit_w``, the watts the
    limit would be sent at. A forced charge or sale asks the adapter's
    support; an adapter that does not say it has it has not. Reads only.
    A limit gap that gives no text is no gap.
    """
    intent = decision.intent
    if intent is BatteryIntent.LIMIT_DISCHARGE:
        fn = getattr(adapter, "discharge_limit_gap", None)
        gap = fn(float(limit_w)) if callable(fn) else None
        return gap if isinstance(gap, str) and gap else None
    cut = sign_cut(decision, adapter)
    if cut:
        # (#1571) the sign setting makes the setpoint a number the entity's
        # range does not take: it would go out as 0 W
        text = getattr(adapter, "sign_cut_text", None)
        why = text(cut, intent) if callable(text) else None
        return why if isinstance(why, str) and why else f"setpoint sign: {cut}"
    if (intent is BatteryIntent.FORCE_CHARGE
            and not getattr(adapter, "supports_forced_charge", False)):
        return "adapter does not support forced charge"
    if (intent is BatteryIntent.FORCE_DISCHARGE
            and not getattr(adapter, "supports_forced_discharge", False)):
        return "adapter does not support forced discharge"
    return None


def sign_cut(decision: "BatteryDecision", adapter: Any) -> str:
    """(#1571) What the sale power entity's range lacks for the setpoint
    this forced sale or charge would write (``forced_sign_cut``):
    ``SIGN_NO_MINUS`` / ``SIGN_NO_PLUS``, else ``""``. An adapter that does
    not say has no cut. Reads only."""
    if decision.intent not in (BatteryIntent.FORCE_CHARGE,
                               BatteryIntent.FORCE_DISCHARGE):
        return ""
    fn = getattr(adapter, "forced_sign_cut", None)
    try:
        cut = fn(decision.intent) if callable(fn) else ""
    except Exception:  # noqa: BLE001 — an adapter that cannot say has no cut
        return ""
    return cut if cut in (SIGN_NO_MINUS, SIGN_NO_PLUS) else ""


def unsent_code(decision: "BatteryDecision", adapter: Any, verb: str) -> str:
    """(#1569) The reason code of a forced op SEM cannot send. (#1571) A
    setpoint whose sign the entity does not take names the setting to
    change; anything else says SEM has no control for it."""
    cut = sign_cut(decision, adapter)
    if verb == NO_SALE_VERB:
        if cut == SIGN_NO_MINUS:
            return RC.BATTERY_SALE_NO_MINUS
        if cut == SIGN_NO_PLUS:
            return RC.BATTERY_SALE_NO_PLUS
        return RC.BATTERY_NO_SALE
    return RC.BATTERY_CHARGE_SIGN if cut else RC.BATTERY_NO_CHARGE


#: (#1571 review) the commands after which nothing of a forced op is left
_NOTHING_LEFT = frozenset({
    BatteryIntent.STOP_FORCE_DISCHARGE, BatteryIntent.STOP_FORCE_CHARGE,
    BatteryIntent.NORMAL, BatteryIntent.OFF, BatteryIntent.LIMIT_DISCHARGE})


def _owes_stop_after_cut(decision: "BatteryDecision", adapter: Any) -> bool:
    """(#1571 review) Does a forced op of SEM's own stand on a battery whose
    range now cuts it? A sale or charge SEM sent (its flag, or the last
    command), or a power strategy SEM switched to its active mode with no
    command since that ends it (a start whose setpoint waited for the
    entity to load). The cut drops the op, so nothing else would stop it."""
    sale = decision.intent is BatteryIntent.FORCE_DISCHARGE
    flag = "_sem_forced_discharge" if sale else "_sem_forced_charge"
    if getattr(adapter, flag, None) is True:
        return True
    last = getattr(adapter, "last_intent", None)
    if last is decision.intent:
        return True
    return (getattr(adapter, "_took_control", None) is True
            and last not in _NOTHING_LEFT)


async def _stop_own_after_cut(decision: "BatteryDecision", adapter: Any) -> None:
    """(#1571 review) The range cuts this forced op, so SEM sends none. One
    that SEM itself started before (the range changed, or the entity loaded
    after the strategy switched) is stopped once: a 0 W stop is never cut.
    A stop that fails is asked again next cycle."""
    if not sign_cut(decision, adapter) or not _owes_stop_after_cut(decision, adapter):
        return
    sale = decision.intent is BatteryIntent.FORCE_DISCHARGE
    _LOGGER.info(
        "actuate_battery(%s): stopping SEM's own %s — the entity's range "
        "now cuts it (#1571)", decision.battery_id,
        "sale" if sale else "grid charge")
    if sale:
        ret = await adapter.command_stop_force_discharge()
        _note_forced_op(adapter, "_sem_forced_discharge", ret,
                        BatteryIntent.STOP_FORCE_DISCHARGE, False)
    else:
        ret = await adapter.command_stop_force_charge()
        _note_forced_op(adapter, "_sem_forced_charge", ret,
                        BatteryIntent.STOP_FORCE_CHARGE, False)


def _no_limit(decision: "BatteryDecision", gap: str) -> "BatteryDecision":
    """(#1427) The decision as the row that says SEM cannot cap: its own
    reason code, the adapter's text, none of the limit's numbers."""
    return cast("BatteryDecision", rewrite(decision, reason_code=RC.BATTERY_NO_LIMIT,
                   reason_params={}, reason=gap))


def unsent_verb(decision: "BatteryDecision",
                adapter: BatteryControlAdapter) -> "str | None":
    """(#1569) The verb SEM records for a forced sale or charge this adapter
    cannot take (:func:`unsent_why`): :data:`NO_SALE_VERB` or
    :data:`NO_CHARGE_VERB`, else None. No command runs for it, so no screen
    may read it as a sale or a charge. A limit is not here: its command
    still runs (#1427). Reads only."""
    if decision.intent not in (BatteryIntent.FORCE_CHARGE,
                               BatteryIntent.FORCE_DISCHARGE):
        return None
    if unsent_why(decision, adapter) is None:
        return None
    return (NO_SALE_VERB if decision.intent is BatteryIntent.FORCE_DISCHARGE
            else NO_CHARGE_VERB)


def _cannot(decision: "BatteryDecision", verb: str, why: str,
            adapter: Any = None) -> "BatteryDecision":
    """(#1569) The decision as the row that says SEM cannot sell or charge:
    its own reason code (:func:`unsent_code`), the adapter's text, none of
    the op's numbers."""
    code = unsent_code(decision, adapter, verb)
    return cast("BatteryDecision", rewrite(decision, reason_code=code,
                                           reason_params={}, reason=why))


def _note_unsent(log: "DecisionLog | None", decision: "BatteryDecision",
                 verb: str, why: str, adapter: Any = None) -> None:
    """(#1569) The live row for a forced op SEM cannot send. It is no start
    row (#1413): nothing goes out, so there is no answer to wait for, and
    the row says SEM cannot, never that the op runs."""
    record_battery(log, _cannot(decision, verb, why, adapter), verb=verb)


def sale_stands(decision: "BatteryDecision", adapter: Any, *,
                observer: bool = False, yielded: bool = False) -> bool:
    """(#1569) After this cycle's command: does a sale SEM sent stand on this
    battery? The status word "selling" asks this, never the decision.

    A sale stands when it landed and was not stopped: ``_sem_forced_discharge``,
    kept by :func:`_note_forced_op` from what landed (a refused start, a
    setpoint held back (#978) or a write that failed is no sale). Not an
    adapter's own ``_forcible_discharging``: one number path sets it after
    a write that failed (review). Live, the decision is a sale the adapter
    can take (:func:`unsent_why`). In watch-only or while SEM yields nothing
    goes out, so only a sale SEM sent before, still in force, counts."""
    landed = getattr(adapter, "_sem_forced_discharge", None) is True
    if observer or yielded:
        return landed
    if getattr(adapter, "_forced_waits", ""):
        # (#1581) the device did not keep SEM's sale and the next send
        # waits: nothing of SEM's sells there now
        return False
    return (decision.intent is BatteryIntent.FORCE_DISCHARGE
            and unsent_why(decision, adapter) is None and landed)


# (#818) The two intents that are decided from POWER numbers — the EV
# protection clamp and its release. Everything else here is decided
# from SOC, the plan, a schedule or the user's own mode, none of which
# a blipping power sensor can move.
_POWER_DERIVED_INTENTS = frozenset({
    BatteryIntent.LIMIT_DISCHARGE, BatteryIntent.NORMAL,
})


def held_on_blind_cycle(decision: Any, adapter: Any, inputs_degraded: bool) -> bool:
    """(#818) Does this cycle send nothing for ``decision``? A flip between
    the power-derived pair on a cycle that cannot see is held. (#1178) The
    shared-limit rule asks it too, so a held battery counts as its last
    command, not as one it will not send."""
    return bool(
        inputs_degraded
        and decision.intent in _POWER_DERIVED_INTENTS
        and getattr(adapter, "last_intent", None) in _POWER_DERIVED_INTENTS
        and decision.intent is not adapter.last_intent
    )


# (#900) The discharge limit follows the load's TREND, not its noise.
# Under LIMIT_DISCHARGE the value written is the live house load, re-decided
# every cycle; the adapters' 100 W hysteresis was narrower than a fridge, so
# a Huawei register was rewritten all day (koen71, and HA-PROD). One rule for
# every adapter: round UP to the step (coverage first — a limit below the
# house load imports from grid), raise the moment the house exceeds the
# current limit, and lower only once the load has fallen a full step plus
# the leak allowance below it. A ±150 W wobble around any level is then one
# write, not one per cycle.
DISCHARGE_LIMIT_STEP_W: float = 250.0
DISCHARGE_LIMIT_LEAK_W: float = 50.0
# Raise fast, lower slow: a drop must persist this many consecutive cycles
# before the limit follows it down. A fridge that cycles 1100 ↔ 1300 W is
# then ONE write (the first exceedance), not a write per cycle; a load that
# really fell is followed within a minute.
DISCHARGE_LIMIT_LOWER_DWELL_CYCLES: int = 6

# (#1173) …but "raise fast" made every burst two writes: up at once, down a
# minute later. PROD, 15.–23.10: 48–143 writes a night, from a kettle or a
# hob for 10–60 s, a house hovering 700–800 W across the 750 W step, and
# the house figure's own jump right after SEM moved the pack. A limit that
# follows the house (``BatteryDecision.follows_load``) now RISES only to a
# level the house has held: for the last ~1 min when that is two steps or
# more above the limit, for the last ~5 min when it is one step. While it
# waits the grid covers the rest of the house, so the pack still never
# feeds the car. Lowering is the side that keeps the pack out of the car,
# so it keeps the rule above. A target (a peak cover, the hold, the blind
# release, the cars' share) still rises at once.
DISCHARGE_LIMIT_FOLLOW_DWELL_CYCLES: int = 6
DISCHARGE_LIMIT_ONE_STEP_DWELL_CYCLES: int = 30

# (#1179) A pack at its floor (empty for its own inverter) sends nothing,
# whatever the limit says, so every move of the limit is a write that does
# nothing. SEM does not know that floor: it is the inverter's own setting,
# and SEM's reserve may be another number. PROD, 30.10 and 01.11: the pack
# sat at 20 % and 0 W all evening, and the limit still moved 15–17 times
# under the car clamp. So the actuator learns it from the pack: this many
# cycles in a row (~1 min) with a limit of at least one step in force, the
# pack idle and the home buying from the grid with no sun
# (``BatteryDecision.pack_idle_soc``). From then on the limit does not
# rise: the pack could not use the room. It still falls, as before; that
# is the side that keeps the pack out of the car once it can send again.
DISCHARGE_LIMIT_FLOOR_CYCLES: int = 6
#: (#1179) …and the count starts again when the pack moves (it sends or
#: takes more than 100 W), when its level is this many points away from the
#: level the count started at, or when no limit of a step is in force.
PACK_FLOOR_SOC_DRIFT: float = 2.0

#: (#1069 review) A forced charge capped by the room under the grid limit
#: is RAISED only after the bigger room held this many cycles (~1 min).
#: Lowering never waits: the limit must never be exceeded. Without it a
#: room wobbling across a 250 W step re-wrote the inverter every cycle —
#: the #538 transaction-ID churn.
FORCED_CHARGE_RAISE_DWELL_CYCLES: int = 6
#: …and after a stop for no room, charging restarts only with this many
#: steps of room: one step of room would stop and start it every cycle.
FORCED_CHARGE_RESTART_STEPS: int = 2


def quantise_discharge_limit_w(raw_w: float, last_w: float) -> float:
    """The discharge limit to command for a house load of ``raw_w``.

    ``last_w`` is the limit the adapter last commanded (``-1`` when none).
    """
    import math
    raw = max(0.0, float(raw_w or 0.0))
    candidate = math.ceil(raw / DISCHARGE_LIMIT_STEP_W) * DISCHARGE_LIMIT_STEP_W
    if last_w is None or last_w < 0:
        return candidate
    if raw > last_w:
        return candidate                      # coverage first
    if last_w - raw >= DISCHARGE_LIMIT_STEP_W + DISCHARGE_LIMIT_LEAK_W:
        return candidate                      # the load really fell
    return float(last_w)                      # noise — hold


def _settled_rise_w(raw_w: float, last_w: float, adapter: BatteryControlAdapter) -> float:
    """(#1173) The limit for a ``follows_load`` decision whose house is above
    the limit in force (``last_w``).

    Keeps the houses of this rise on the adapter: the cycles in a row above
    ``last_w``, at most ``DISCHARGE_LIMIT_ONE_STEP_DWELL_CYCLES`` of them.
    After a rise only the cycles still above the new limit stay in it, and
    a write that failed leaves it whole, so the next cycle tries again at
    once. The limit rises to the level the house held over the last short
    wait if that is two steps or more, else to the level it held over the
    long wait; until then it stays ``last_w``.
    """
    import math
    raw = max(0.0, float(raw_w or 0.0))
    kept = getattr(adapter, "_limit_rise", None)
    houses: list[Any] = []
    for h in reversed(kept if isinstance(kept, tuple) else ()):
        if not h > last_w:
            break
        houses.insert(0, h)
    houses = (houses + [raw])[-DISCHARGE_LIMIT_ONE_STEP_DWELL_CYCLES:]
    _set(adapter, "_limit_rise", tuple(houses))
    step = DISCHARGE_LIMIT_STEP_W
    if len(houses) >= DISCHARGE_LIMIT_FOLLOW_DWELL_CYCLES:
        held = math.ceil(
            min(houses[-DISCHARGE_LIMIT_FOLLOW_DWELL_CYCLES:]) / step) * step
        if held - last_w >= 2 * step:
            return float(held)
    if len(houses) >= DISCHARGE_LIMIT_ONE_STEP_DWELL_CYCLES:
        return float(math.ceil(min(houses) / step) * step)
    return last_w


def _limit_entity_w(adapter: BatteryControlAdapter) -> float | None:
    """(#1179 review) What the adapter's discharge limit entity holds now,
    in W, or ``None`` when there is none or it cannot be read."""
    ent = getattr(adapter, "_discharge_control_entity", None)
    hass = getattr(adapter, "_hass", None)
    if not isinstance(ent, str) or not ent or hass is None:
        return None
    try:
        from .units import power_state_to_watts
        w = power_state_to_watts(hass.states.get(ent))
        return None if w is None or w != w else float(w)
    except Exception:  # noqa: BLE001 — a stand-in adapter reads nothing
        return None


def _pack_at_floor(decision: BatteryDecision, adapter: BatteryControlAdapter, last_w: float, in_force: bool) -> Any | None:
    """(#1179) The level this pack has shown its floor at, under the limit in
    force (``last_w``), or ``None`` while it has not.

    Keeps ``(soc, cycles)`` on the adapter as ``_pack_floor``. A cycle counts
    when a limit of at least one step is in force — SEM's record of it AND
    what the entity holds now — and the decision shows the pack idle
    (``pack_idle_soc``). The pack moving (``pack_moves``), no such limit in
    force, or a level ``PACK_FLOOR_SOC_DRIFT`` points from the count's own
    start begins it again. A cycle with no reading, or an entity that cannot
    be read, keeps it.

    (review) The entity, because a limit someone else set to 0 W (an app,
    a register that did not keep SEM's write) also leaves a full pack idle.
    Learnt from SEM's record alone, that held every rise, and the held value
    is the record, so the same-value skip never wrote the entity again."""
    if (not in_force or last_w < DISCHARGE_LIMIT_STEP_W
            or getattr(decision, "pack_moves", False) is True):
        _set(adapter, "_pack_floor", None)
        return None
    held_w = _limit_entity_w(adapter)
    if held_w is not None and held_w < DISCHARGE_LIMIT_STEP_W:
        _set(adapter, "_pack_floor", None)
        return None
    kept = getattr(adapter, "_pack_floor", None)
    if not isinstance(kept, tuple):
        kept = None
    soc = getattr(decision, "pack_idle_soc", None)
    if soc is not None and held_w is not None:
        if kept is None or abs(float(soc) - kept[0]) >= PACK_FLOOR_SOC_DRIFT:
            kept = (float(soc), 0)
        kept = (kept[0], min(kept[1] + 1, DISCHARGE_LIMIT_FLOOR_CYCLES))
        _set(adapter, "_pack_floor", kept)
    if kept is not None and kept[1] >= DISCHARGE_LIMIT_FLOOR_CYCLES:
        return kept[0]
    return None


async def _note_hold_or_charge(adapter: BatteryControlAdapter, decision: BatteryDecision) -> None:
    """(#1439 r3) The forced charge that landed: the keep-full hold, or a
    charge (the night block, a manual Force charge, a negative price).
    ``decide_battery`` lets the hold go on only from itself or from a
    charge that reached its target; any other charge is stopped first, as
    the select path writes no lower target and it would run on to its own.
    (#1465) Saved with SEM's record of the charge: after a restart the
    adopted charge keeps its kind (``async_adopt_running_charge``)."""
    if (getattr(adapter, "_sem_forced_charge", None) is True
            and getattr(adapter, "last_error", None) is None
            and getattr(adapter, "last_intent", None)
            is BatteryIntent.FORCE_CHARGE):
        is_hold = decision.reason_code == RC.BATTERY_KEEP_FULL
        _set(adapter, "_charge_is_hold", is_hold)
        await _save_charge_kind(adapter, is_hold)


async def _save_charge_kind(adapter: BatteryControlAdapter, is_hold: bool) -> None:
    """(#1465) The kind on disk, beside SEM's record of the charge. Never
    raises; saves only while the record names the battery, on a change."""
    from .battery_adapters.base import BatteryControlAdapter
    if isinstance(adapter, BatteryControlAdapter):
        await adapter.async_note_charge_kind(is_hold)


def _note_forced_op(adapter: BatteryControlAdapter, attr: str, ret: Any, landed_intent: BatteryIntent, value: bool) -> None:
    """(#1066) Record, per direction, that a forced op started or stopped.

    Only on evidence it LANDED: the adapter recorded the intent (every brand
    does on success, #589), or the command answered ``True`` (Deye's sell
    and its stop return a bool and record no intent — review). A command
    that failed leaves the flag as it was, so a stop is retried and a start
    that never happened stops nothing.

    ``decide_battery`` reads these through ``forced_ops``: the scheduler's
    stop verdict wins only while its direction is not known stopped, and a
    ``True`` is stopped before anything else. A stop routed as the OTHER
    direction (an arbitrage stop after a night charge) leaves this one
    ``True`` here — unless the stop's own NORMAL ended the charge too
    (#1181, ``BatteryControlAdapter._stop_own_charge``).
    """
    landed = ret is True or getattr(adapter, "last_intent", None) is landed_intent
    if landed:
        _set(adapter, attr, value)
    if value is False:
        # A stop: count the cycles it has not landed (#1066 review round 2 —
        # decide_battery lets protection through every other cycle after a
        # few, so a stop that can never land does not starve it for good).
        _set(adapter, "_sem_stop_misses", 0 if landed else
             int(getattr(adapter, "_sem_stop_misses", 0) or 0) + 1)
    else:
        _set(adapter, "_sem_stop_misses", 0)


#: (#1413) how long a forced start may stay off before its row says so. A
#: select that shows the new value a cycle later (a Modbus direction select,
#: a power strategy) is a wait, not a failure. The slowest is a cloud hold
#: mode: ``hold_select.SHOW_WITHIN_S`` (60 s), one re-send, 60 s again, and
#: each step may end one cycle late (a cycle is up to 60 s): 2 × (60 + 60).
NOT_STARTED_AFTER_S = 240.0
_now = time.monotonic


def _given_up(adapter: BatteryControlAdapter) -> bool:
    """(#1413) The adapter says no charge will come of this block: the
    inverter refused it, or SEM could not set the charge target."""
    return (getattr(adapter, "charge_refused", False) is True
            or getattr(adapter, "charge_target_unset", False) is True)


def _record_forced_start(log: DecisionLog | None, decision: BatteryDecision, adapter: BatteryControlAdapter, ret: Any, value_w: float,
                         not_started_code: str, error_before: Any = None) -> None:
    """(#1413) The decision log's row for a forced charge or sale, written
    AFTER the command, from its answer (class 192: a write's "no" is read
    before anything claims the result). Before, the row went out first, so
    a start that failed still said "the plan charges the battery now".

    * The start went out: the adapter answered True, or it holds this
      intent with no error. The row the decision asked for, with the watts
      sent.
    * The adapter holds this intent but names an error: a re-send failed
      while an earlier start still stands. No row.
    * The start is off: no True, and the adapter does not hold this intent.
      The row says the start did not happen, with no watts — at once when
      this command's error comes with the adapter giving the charge up,
      else once it stayed off for ``NOT_STARTED_AFTER_S``. Its text is the last error a command of this
      run set; an error left from another command (``error_before``, read
      before the command) is not this start's.
    """
    intent = decision.intent
    error = getattr(adapter, "last_error", None)
    holds = getattr(adapter, "last_intent", None) is intent
    if ret is True or (error is None and holds):
        _set(adapter, "_start_off", None)
        record_battery(log, decision, value_w=value_w)
        return
    if holds:
        return
    now = _now()
    kept = getattr(adapter, "_start_off", None)
    since, text = ((kept[1], kept[2]) if isinstance(kept, tuple)
                   and len(kept) == 3 and kept[0] is intent else (now, ""))
    fresh = isinstance(error, str) and bool(error) and error != error_before
    if fresh:
        text = error
    _set(adapter, "_start_off", (intent, since, text))
    # a give-up counts at once only with this command's own "no": a refusal
    # is kept for 24 h, and a new start's first wait must not read as one
    if (now - since >= NOT_STARTED_AFTER_S
            or (fresh and intent is BatteryIntent.FORCE_CHARGE
                and _given_up(adapter))):
        record_battery(log, rewrite(
            decision, reason_code=not_started_code,
            reason=text or "the start has not happened"))


async def _settle_charge_target(adapter: BatteryControlAdapter) -> None:
    """(#1180) A charge-target value SEM has to put back and has not seen
    land is checked — and sent again when due — on a cycle that sends no
    forced charge, never by re-sending the stop. Never raises."""
    from .battery_adapters.charge_target import ChargeTargetHold
    hold = getattr(getattr(adapter, "_charge_adapter", None), "target_hold", None)
    if not isinstance(hold, ChargeTargetHold):
        return
    try:
        await hold.settle()
    except Exception:  # noqa: BLE001 — a put-back never costs a cycle
        _LOGGER.debug("charge target put-back failed", exc_info=True)


def _set(adapter: BatteryControlAdapter, attr: str, value: Any) -> None:
    try:
        setattr(adapter, attr, value)
    except Exception:  # noqa: BLE001 — a read-only stub is not a failure
        pass


#: (arch audit 3A) What the write-damping steps below remember of what was
#: SENT. Watch-only runs the same steps on its own copy of these (the
#: would-history), so its rows follow exactly what live would send; live
#: never reads that copy.
_SEND_HISTORY = (
    "last_intent", "last_discharge_limit_w", "_limit_lower_streak",
    "_limit_follows", "_limit_rise", "_pack_floor", "_floor_held",
    "_room_stopped", "_capped_charge_w", "_capped_raise_streak",
    # the command in force, as it would have gone out (its own reason)
    "_sent_decision",
)


class _WouldView:
    """(arch audit 3A) The adapter as watch-only's damping steps see it: the
    send history comes from (and goes to) the would-history; every other
    read passes through. Nothing is ever written to the adapter."""

    def __init__(self, adapter: BatteryControlAdapter, store: dict[str, Any]) -> None:
        object.__setattr__(self, "_adapter", adapter)
        object.__setattr__(self, "_store", store)

    def __getattr__(self, name: str) -> Any:
        if name in _SEND_HISTORY:
            return self._store.get(name)
        return getattr(self._adapter, name)

    def __setattr__(self, name: str, value: Any) -> None:
        if name in _SEND_HISTORY:
            self._store[name] = value


def _would_view(adapter: BatteryControlAdapter) -> "_WouldView":
    """(arch audit 3A) Watch-only's view of ``adapter``. The would-history
    starts as a copy of the live send history when watch-only begins, and a
    live cycle drops it (:func:`_dispatch_battery`), so a mode switch never
    carries it into live."""
    store = getattr(adapter, "_would_history", None)
    if not isinstance(store, dict):
        store = {}
        for k in _SEND_HISTORY:
            v = getattr(adapter, k, None)
            # only a real remembered value is copied (a stand-in that
            # answers every name is no history)
            store[k] = v if isinstance(v, (BatteryIntent, int, float, tuple)) else None
        _set(adapter, "_would_history", store)
    return _WouldView(adapter, store)


def _observe_standing(view: _WouldView | BatteryControlAdapter, controller: Any) -> None:
    """(arch audit 3A) A watch-only cycle that would send nothing keeps the
    command in force on the observer roster (it is swept every cycle) —
    that command with its OWN reason, never paired with this cycle's."""
    standing = getattr(view, "_sent_decision", None)
    if isinstance(standing, tuple) and len(standing) == 2:
        _observe(standing[0], controller=controller, action=standing[1])


def _note_protection_cycle(adapter: BatteryControlAdapter) -> None:
    """(#1066) NORMAL / LIMIT_DISCHARGE went out while a forced op SEM started
    is still not seen to stop — decide_battery yielded to protection this
    cycle. Advance the count so the next cycle tries the stop again."""
    if (getattr(adapter, "_sem_forced_charge", None) is True
            or getattr(adapter, "_sem_forced_discharge", None) is True):
        _set(adapter, "_sem_stop_misses",
             int(getattr(adapter, "_sem_stop_misses", 0) or 0) + 1)


def _calm_capped_charge(decision: BatteryDecision, adapter: BatteryControlAdapter) -> BatteryDecision | None:
    """(#1069 review) The forced charge under the limit, without churn.

    Lower at once; raise only after the bigger room held for
    ``FORCED_CHARGE_RAISE_DWELL_CYCLES``; after a no-room stop, restart only
    with ``FORCED_CHARGE_RESTART_STEPS`` steps of room. ``None`` = hold the
    stop, write nothing. A charge not shaped by the room passes unchanged."""
    from .decide_battery import FORCED_CHARGE_STEP_W
    if not decision.room_capped:
        if (decision.reason_code == RC.BATTERY_KEEP_FULL
                and getattr(adapter, "_room_stopped", False)):
            # (#1439) a hold stopped for the peak limit comes back only once
            # the room has held for the raise dwell: the pack's own cover
            # moves the room, and each flip is three cloud writes
            streak = int(getattr(adapter, "_capped_raise_streak", 0) or 0) + 1
            if streak < FORCED_CHARGE_RAISE_DWELL_CYCLES:
                _set(adapter, "_capped_raise_streak", streak)
                return None
        _set(adapter, "_capped_charge_w", None)
        _set(adapter, "_capped_raise_streak", 0)
        _set(adapter, "_room_stopped", False)
        return decision
    want_w = float(decision.charge_power_w)
    if getattr(adapter, "_room_stopped", False):
        if want_w < FORCED_CHARGE_RESTART_STEPS * FORCED_CHARGE_STEP_W:
            _set(adapter, "_capped_raise_streak", 0)   # (#1439) the dwell restarts
            return None
        _set(adapter, "_room_stopped", False)
        _set(adapter, "_capped_charge_w", None)
    last_w = getattr(adapter, "_capped_charge_w", None)
    streak = 0
    _charging = getattr(adapter, "last_intent", None) is BatteryIntent.FORCE_CHARGE
    if last_w is not None and want_w > last_w and _charging:
        streak = int(getattr(adapter, "_capped_raise_streak", 0) or 0) + 1
        if streak < FORCED_CHARGE_RAISE_DWELL_CYCLES:
            want_w = last_w
        else:
            streak = 0
    _set(adapter, "_capped_raise_streak", streak)
    _set(adapter, "_capped_charge_w", want_w)
    if want_w != float(decision.charge_power_w):
        # (#1174) the raise waits for the room to hold: the battery charges
        # more slowly than asked, and the row says so
        decision = rewrite(decision, charge_power_w=want_w,
                           reason_code=RC.BATTERY_CHARGE_SLOWED)
    return decision


async def actuate_battery(
    decision: "BatteryDecision",
    adapter: "BatteryControlAdapter",
    *,
    observer: bool = False,
    controller: Any = None,
    inputs_degraded: bool = False,
    yielded: bool = False,
) -> None:
    """Apply a per-battery decision through the adapter (see
    :func:`_dispatch_battery`), then, on a cycle that sends no forced
    charge, settle a charge target SEM still has to put back (#1180). After
    the command, so a stop turns the switch off before the value goes back.
    Never in observer mode."""
    await _dispatch_battery(decision, adapter, observer=observer,
                            controller=controller,
                            inputs_degraded=inputs_degraded,
                            yielded=yielded)
    if (not observer and not yielded
            and decision.intent is not BatteryIntent.FORCE_CHARGE):
        await _settle_charge_target(adapter)


async def _dispatch_battery(
    decision: "BatteryDecision",
    adapter: "BatteryControlAdapter",
    *,
    observer: bool = False,
    controller: Any = None,
    inputs_degraded: bool = False,
    yielded: bool = False,
) -> None:
    """Apply a per-battery decision through the adapter.

    Args:
        decision: The output of ``decide_battery(view)`` this cycle.
        adapter: The brand-specific adapter wrapping this battery.
        observer: Observer mode — cut the trigger. The decision still ran
            for real; this seam only records what it WOULD command
            (see :func:`_observe`).
        controller: The :class:`SurplusController` that owns the shared
            ``observer_decisions`` surface. Optional.
    """
    # (#1084) The decision log's battery seam. Each branch below notes the
    # command at the point it really leaves (after the holds that send
    # nothing), with the watts it sends. Recording only. (#1413) A forced
    # charge or sale is noted after its command, from the answer.
    _log = log_of(controller)
    if not observer:
        # (arch audit 3A) every live cycle drops watch-only's copy — a
        # yielded one too, so the next watch-only starts from live again
        _set(adapter, "_would_history", None)
    # (#1164) What this battery was asked to charge at, as SENT: the FORCE_CHARGE
    # branch below sets it once its command goes out. Every other path — a
    # stop, a held stop after no room, observer, another intent — asks for
    # none, so a pack SEM did not ask to charge is never read as full.
    _set(adapter, "_sem_charge_asked_w", 0.0)
    # (#1362) the pack's own power, for the check that a hold is kept
    _set(adapter, "_pack_w", getattr(decision, "pack_w", None))
    # (#1362) …and for the check that a put-back reached the inverter
    _set(adapter, "_pack_idle_soc", getattr(decision, "pack_idle_soc", None))
    # (#1544) …and that SEM asks for a limit now, live, for the same check
    _set(adapter, "_limit_live", decision.intent is BatteryIntent.LIMIT_DISCHARGE
         and not observer and not yielded)
    # (#1165) …and the same for a sale, set by the FORCE_DISCHARGE branch.
    _set(adapter, "_sem_discharge_asked_w", 0.0)
    if (decision.intent not in (BatteryIntent.FORCE_CHARGE,
                                BatteryIntent.FORCE_DISCHARGE)
            or observer or yielded):
        # (#1413) the time a start stays off counts over one run of
        # forced cycles that each send it
        _set(adapter, "_start_off", None)
    if (decision.intent is not BatteryIntent.LIMIT_DISCHARGE
            or observer or yielded):
        # (#1179) a pack's floor is learnt again under the next limit
        _set(adapter, "_pack_floor", None)
        _set(adapter, "_floor_held", False)
    if yielded:
        # (#1079) Another party steers this battery and the user said SEM
        # yields: no adapter method runs, so nothing is written. Observer
        # mode, when on, still wins above — it withholds the same way.
        if not observer:
            log_on_change(
                _LOGGER, f"yield:battery:{decision.battery_id}", logging.INFO,
                "YIELD · %s is steered by another party, SEM withholds %s",
                decision.battery_id, decision.intent.value,
            )
            return
    # (arch audit 3A) Watch-only runs the SAME steps as live — the blind-cycle
    # hold, the limit's damping, the capped charge's dwell — on its own
    # would-history, and withholds only the write. Its row is the command
    # live would send. A live cycle drops the would-history.
    h: Any
    h = adapter
    if observer:
        h = _would_view(adapter)
        _set(adapter, "_limit_rise", None)   # (#1173) live's wait is for real cycles
    if observer and decision.intent is not BatteryIntent.LIMIT_DISCHARGE:
        # (#1179) the would-history learns its floor again too
        h._pack_floor = None
        h._floor_held = False

    def _would(row: Any, *, value_w: float | None = None, verb: str | None = None, action: str | None = None, sent: BatteryIntent | None = None) -> None:
        """Watch-only: record the row and move the would-history as the
        command would have (``sent``: the intent it would leave in force)."""
        record_battery(_log, row, value_w=value_w, observer=True,
                       **({"verb": verb} if verb else {}))
        _observe(row, controller=controller, action=action)
        if sent is not None:
            h.last_intent = sent
            h._sent_decision = (row, action)

    # (#818) A cycle that cannot see must not flip the EV protection
    # clamp. LIMIT_DISCHARGE engages when solar surplus sits below the
    # assist gate — so on a Huawei modbus install the fabricated 0 W
    # engaged it, the source recovered 30 s later and it released, ~50
    # times a day. Each flip is a real modbus write, which is the churn
    # #538 had to make idempotent in the first place.
    #
    # Narrow on purpose: ONLY the power-derived pair, and only a CHANGE
    # between them. Force charge/discharge, OFF, arbitrage and the
    # scheduler are decided from SOC, the plan or the user's own mode,
    # and pass through a dark cycle untouched.
    if held_on_blind_cycle(decision, h, inputs_degraded):
        log_on_change(
            _LOGGER, f"degraded:{decision.battery_id}", logging.DEBUG,
            "actuate_battery(%s): inputs degraded — holding %s, not "
            "flipping to %s on a blind cycle",
            decision.battery_id, h.last_intent, decision.intent,
        )
        # (#1544) the command in force stays: a limit is not lifted by it
        _set(adapter, "_limit_live", not observer
             and h.last_intent is BatteryIntent.LIMIT_DISCHARGE)
        if observer:
            _observe_standing(h, controller)
        return

    if decision.intent is BatteryIntent.OFF:
        if observer:
            _would(decision, sent=BatteryIntent.OFF)
            return
        record_battery(_log, decision)
        await adapter.command_off()
        log_on_change(   # (#762) transition-gated
            _LOGGER, f"actuate:{decision.battery_id}", logging.DEBUG,
            "actuate_battery(%s): OFF (hands-off) — %s",
            decision.battery_id, decision.reason,
        )
        return

    if decision.intent is BatteryIntent.NORMAL:
        if observer:
            # command_normal writes the pack's maximum as its limit
            _max = getattr(adapter, "_max_discharge_w", None)
            if isinstance(_max, (int, float)) and not isinstance(_max, bool):
                h.last_discharge_limit_w = float(_max)
            _would(decision, sent=BatteryIntent.NORMAL)
            return
        record_battery(_log, decision)
        await adapter.command_normal()
        _note_protection_cycle(adapter)
        log_on_change(   # (#762) 1424 identical lines/day on .175
            _LOGGER, f"actuate:{decision.battery_id}", logging.DEBUG,
            "actuate_battery(%s): NORMAL — %s",
            decision.battery_id, decision.reason,
        )
        return

    if decision.intent is BatteryIntent.LIMIT_DISCHARGE:
        # (#900) quantised against what the adapter last commanded, so the
        # register follows the load's trend and not the fridge.
        # (#1173) A 0 W limit is a limit: ``or -1.0`` read it as none, so
        # the next one went out at once whatever it was (class 105).
        _last = getattr(h, "last_discharge_limit_w", None)
        last_w = -1.0 if _last is None else float(_last)
        limit_w = quantise_discharge_limit_w(decision.discharge_limit_w, last_w)
        # Lowering waits for the drop to persist; raising never waits.
        # (#1066) …and the wait is for a limit already in force. Coming from
        # NORMAL the anchor is the pack's MAX, so the first cap read as a
        # "lowering" and the pack fed a newly plugged-in car for six cycles.
        streak = int(getattr(h, "_limit_lower_streak", 0) or 0)
        _in_force = getattr(h, "last_intent", None) is BatteryIntent.LIMIT_DISCHARGE
        # (#1173) …except a limit that follows the house: it rises only to
        # a level the house has held — when the limit in force is one too.
        # Out of a target (the 0 W hold, a cover) the clamp lands at once.
        _following = getattr(h, "_limit_follows", None) is True
        if (decision.follows_load is True and _following and _in_force
                and last_w >= 0 and limit_w > last_w):
            limit_w = _settled_rise_w(decision.discharge_limit_w, last_w, h)
            streak = 0
        elif last_w >= 0 and limit_w < last_w and _in_force:
            _set(h, "_limit_rise", None)
            streak += 1
            if streak < DISCHARGE_LIMIT_LOWER_DWELL_CYCLES:
                limit_w = last_w
        else:
            _set(h, "_limit_rise", None)
            streak = 0
        # (#1179) A pack at its floor cannot use a higher limit: the rise
        # stays unsent. A fall still goes out by the rule above.
        _floor_soc = _pack_at_floor(decision, h, last_w, _in_force)
        if _floor_soc is not None and limit_w > last_w:
            limit_w = last_w
        if (_floor_soc is not None) != (getattr(h, "_floor_held", False) is True):
            _set(h, "_floor_held", _floor_soc is not None)
            if _floor_soc is not None:
                _LOGGER.info(
                    "actuate_battery(%s): the pack sends nothing at %.0f%% — "
                    "the discharge limit does not rise (#1179)",
                    decision.battery_id, _floor_soc)
            else:
                _LOGGER.info(
                    "actuate_battery(%s): the discharge limit follows the "
                    "house again (#1179)", decision.battery_id)
        _set(h, "_limit_lower_streak", streak)
        # (#1427) the row says what goes out: no cap when the adapter has
        # none for these watts. The command still runs; its brand writer
        # sets ``last_error`` and records no limit.
        _gap = unsent_why(decision, adapter, limit_w)
        if observer and isinstance(getattr(adapter, "_limit_writer", None), str):
            # (#1178) another battery writes this shared limit this cycle:
            # live holds this one's write back, so watch-only sends nothing
            # for it either; it takes the writer's limit after the cycle
            # (``battery_shared_limit``).
            h.last_intent = BatteryIntent.LIMIT_DISCHARGE
            h._limit_follows = False
            return
        if observer:
            if _gap is None:
                h.last_discharge_limit_w = limit_w
                _would(rewrite(decision, reason_code=decision.reason_code or "",
                               discharge_limit_w=limit_w),
                       value_w=limit_w, sent=BatteryIntent.LIMIT_DISCHARGE)
            else:
                h.last_discharge_limit_w = -1.0
                _would(_no_limit(decision, _gap), verb=NO_LIMIT_VERB,
                       action=NO_LIMIT_VERB, sent=BatteryIntent.LIMIT_DISCHARGE)
            h._limit_follows = decision.follows_load is True and _gap is None
            return
        if _gap is None:
            record_battery(_log, decision, value_w=limit_w)
        else:
            record_battery(_log, _no_limit(decision, _gap), verb=NO_LIMIT_VERB)
        await adapter.command_limit_discharge(limit_w)
        # (#1173) what the limit in force is; a write that did not land
        # leaves the old one, which this cannot vouch for
        _set(adapter, "_limit_follows", decision.follows_load is True and getattr(
            adapter, "last_discharge_limit_w", None) == limit_w)
        _note_protection_cycle(adapter)
        log_on_change(   # (#762) the watts wobble; the gate strips digits
            _LOGGER, f"actuate:{decision.battery_id}", logging.DEBUG,
            "actuate_battery(%s): LIMIT_DISCHARGE %.0f W (raw %.0f W) — %s",
            decision.battery_id, limit_w, decision.discharge_limit_w, decision.reason,
        )
        return

    if decision.intent is BatteryIntent.FORCE_CHARGE:
        calmed = _calm_capped_charge(decision, h)
        if calmed is None:
            if observer:
                _observe_standing(h, controller)
            else:
                await _settle_charge_target(adapter)   # (#1180) nothing goes out
            return
        decision = calmed
        _why = unsent_why(decision, adapter)   # (#1427) one rule
        if _why is not None:
            log_on_change(   # (#762) once per episode, not per cycle
                _LOGGER, f"actuate:{decision.battery_id}", logging.WARNING,
                "actuate_battery(%s): forced charge decision dropped — "
                "%s (%s)",
                decision.battery_id, _why, decision.reason,
            )
            # (#1569) the row says SEM cannot charge it, live and watch-only;
            # nothing goes out, so nothing new is in force
            if observer:
                _would(_cannot(decision, NO_CHARGE_VERB, _why, adapter),
                       verb=NO_CHARGE_VERB, action=NO_CHARGE_VERB)
            else:
                _note_unsent(_log, decision, NO_CHARGE_VERB, _why, adapter)
                await _stop_own_after_cut(decision, adapter)    # (#1571)
            return
        if observer:
            _would(decision, value_w=decision.charge_power_w,
                   sent=BatteryIntent.FORCE_CHARGE)
            return
        if decision.reason_code != RC.BATTERY_KEEP_FULL:
            # (#1465 review) Not the hold: "another charge" is on disk
            # before the write that raises the target, so a restart before
            # it lands never reads a running hold. Memory keeps what runs
            # until it lands; a first start has no name yet and saves none.
            await _save_charge_kind(adapter, False)
        error_before = getattr(adapter, "last_error", None)
        ret = await adapter.command_force_charge(
            decision.target_soc,
            decision.charge_power_w,
            decision.duration_min,
        )
        _note_forced_op(adapter, "_sem_forced_charge", ret,
                        BatteryIntent.FORCE_CHARGE, True)
        await _note_hold_or_charge(adapter, decision)  # (#1439 r3, #1465)
        # (#1413) the row from the answer, not before the command
        _record_forced_start(_log, decision, adapter, ret,
                             decision.charge_power_w,
                             RC.BATTERY_CHARGE_NOT_STARTED, error_before)
        # (#1164 review) Asked only if it went out: a withheld setpoint
        # (#978) or a failed start leaves ``last_error`` set.
        if (getattr(adapter, "last_error", None) is None
                and getattr(adapter, "last_intent", None)
                is BatteryIntent.FORCE_CHARGE):
            _set(adapter, "_sem_charge_asked_w", float(decision.charge_power_w))
        _LOGGER.debug(
            "actuate_battery(%s): FORCE_CHARGE target_soc=%.0f%% "
            "power=%.0f W duration=%dm — %s",
            decision.battery_id, decision.target_soc,
            decision.charge_power_w, decision.duration_min,
            decision.reason,
        )
        return

    if decision.intent is BatteryIntent.STOP_FORCE_CHARGE:
        if decision.room_capped:
            # (#1069 review) stopped for no room: once is enough. The
            # scheduler keeps asking every cycle; the stop is not re-sent.
            if (getattr(h, "_room_stopped", False)
                    and getattr(h, "last_intent", None)
                    is BatteryIntent.STOP_FORCE_CHARGE):
                # (#1439) no room again: the restart dwell starts over
                _set(h, "_capped_raise_streak", 0)
                if observer:
                    _observe_standing(h, controller)
                return
            _set(h, "_room_stopped", True)
        _set(h, "_capped_charge_w", None)
        _set(h, "_capped_raise_streak", 0)
        if observer:
            _would(decision, sent=BatteryIntent.STOP_FORCE_CHARGE)
            return
        record_battery(_log, decision)
        ret = await adapter.command_stop_force_charge()
        _note_forced_op(adapter, "_sem_forced_charge", ret,
                        BatteryIntent.STOP_FORCE_CHARGE, False)
        if getattr(adapter, "_sem_forced_charge", None) is False:
            _set(adapter, "_charge_is_hold", None)     # (#1439 r3) none runs
        _LOGGER.debug(
            "actuate_battery(%s): STOP_FORCE_CHARGE — %s",
            decision.battery_id, decision.reason,
        )
        return

    if decision.intent is BatteryIntent.FORCE_DISCHARGE:
        _why = unsent_why(decision, adapter)   # (#1427) one rule
        if _why is not None:
            log_on_change(   # (#1569) once per episode, not every cycle
                _LOGGER, f"actuate:{decision.battery_id}", logging.WARNING,
                "actuate_battery(%s): sale dropped — %s (%s)",
                decision.battery_id, _why, decision.reason,
            )
            # (#1569) the row says SEM cannot sell from it, live and
            # watch-only: "selling" for a sale nobody sent is the bug
            if observer:
                _would(_cannot(decision, NO_SALE_VERB, _why, adapter),
                       verb=NO_SALE_VERB, action=NO_SALE_VERB)
            else:
                _note_unsent(_log, decision, NO_SALE_VERB, _why, adapter)
                await _stop_own_after_cut(decision, adapter)    # (#1571)
            return
        if observer:
            _would(decision, value_w=decision.discharge_power_w,
                   sent=BatteryIntent.FORCE_DISCHARGE)
            return
        error_before = getattr(adapter, "last_error", None)
        ret = await adapter.command_force_discharge(
            decision.discharge_power_w, decision.floor_soc,
        )
        _note_forced_op(adapter, "_sem_forced_discharge", ret,
                        BatteryIntent.FORCE_DISCHARGE, True)
        # (#1413) the same rule as the charge: the row from the answer
        _record_forced_start(_log, decision, adapter, ret,
                             decision.discharge_power_w,
                             RC.BATTERY_SELL_NOT_STARTED, error_before)
        # (#1165) Asked only if it went out or stands. One adapter answers
        # True and records no intent; the rest record the intent and clear
        # ``last_error``, on a repeat too; a failed write or a withheld
        # setpoint (#978) sets it and keeps the old intent.
        if ret is True or (
                getattr(adapter, "last_error", None) is None
                and getattr(adapter, "last_intent", None)
                is BatteryIntent.FORCE_DISCHARGE):
            _set(adapter, "_sem_discharge_asked_w",
                 float(decision.discharge_power_w))
        _LOGGER.info(
            "actuate_battery(%s): FORCE_DISCHARGE %.0f W (floor %.0f%%) — %s",
            decision.battery_id, decision.discharge_power_w,
            decision.floor_soc, decision.reason,
        )
        return

    if decision.intent is BatteryIntent.STOP_FORCE_DISCHARGE:
        if observer:
            _would(decision, sent=BatteryIntent.STOP_FORCE_DISCHARGE)
            return
        record_battery(_log, decision)
        ret = await adapter.command_stop_force_discharge()
        _note_forced_op(adapter, "_sem_forced_discharge", ret,
                        BatteryIntent.STOP_FORCE_DISCHARGE, False)
        _LOGGER.debug(
            "actuate_battery(%s): STOP_FORCE_DISCHARGE — %s",
            decision.battery_id, decision.reason,
        )
        return

    _LOGGER.error(  # type: ignore[unreachable]  # every intent is answered above; this line is for a new one
        "actuate_battery(%s): unknown intent %r",
        decision.battery_id, decision.intent,
    )


async def restore_discharge_limit_on_startup(
    hass: HomeAssistant, config: dict[str, Any], yielded: bool = False,
) -> None:
    """Startup-only: push the configured max discharge limit.

    (#624 — relocated from the deleted ``BatteryProtectionMixin``.)
    After a restart the adapter's ``last_discharge_limit_w`` hysteresis
    is empty, so a stale limit left behind by a previous run could leak
    past ``decide_battery``'s NORMAL intent. This unconditionally pushes
    the configured max on startup.
    """
    # Observer mode is a hard read-only boundary. Startup restoration used to
    # bypass the normal per-cycle observer gate and could therefore write to
    # hardware before the observer switch had been synchronised.
    if config.get("observer_mode", False):
        _LOGGER.info(
            "Startup: observer mode active — battery discharge restore skipped"
        )
        return
    # (#1079 review) A restart is exactly the moment this must not clobber
    # another party's own limit — the one case the yield feature exists for.
    if yielded:
        _LOGGER.info(
            "Startup: battery yielded to another party — discharge restore "
            "skipped (#1079)"
        )
        return

    max_discharge = config.get("battery_max_discharge_power", 5000)

    # #691 — a multi-battery install carries PER-battery control entities
    # (``battery_discharge_control_entities``, #523); restoring only the
    # global key left each unit's stale limit in place across a restart.
    # Restore every configured surface, de-duplicated (all units of one
    # inverter bank may share a single entity).
    entities: list[str] = []
    global_ent = config.get("battery_discharge_control_entity", "")
    if global_ent:
        entities.append(global_ent)
    per_battery = config.get("battery_discharge_control_entities")
    if isinstance(per_battery, list):
        entities.extend(e for e in per_battery if e)

    for control_entity in dict.fromkeys(entities):
        # (#1301) A pack whose control stops below the configured maximum
        # refused that value and kept its stale limit; ask for its own top.
        # (#1158) a limit in percent is read with the same base the
        # adapter writes it with: the configured maximum is its 100 %
        own_max = entity_max_watts(hass, control_entity,
                                   percent_of_w=max_discharge)
        target = max_discharge if own_max is None else min(max_discharge, own_max)
        prepared = prepare_power_setpoint(hass, control_entity, target,
                                          percent_of_w=max_discharge)
        if prepared is None:
            continue

        if prepared.current_value < prepared.value:
            await hass.services.async_call(
                prepared.domain, "set_value",
                {"entity_id": control_entity, "value": prepared.value},
                blocking=True,
            )
            _LOGGER.info(
                "Startup: restored battery discharge limit on %s from %.3f%s "
                "to %.3f%s",
                control_entity,
                prepared.current_value,
                prepared.unit,
                prepared.value,
                prepared.unit,
            )


def active_discharge_limit(adapters: Any) -> "float | None":
    """(#625 phase 4, extracted) The tightest ACTIVE discharge limit across
    the per-battery adapter fleet, for the discharge-limit sensor (#375).

    The protection gate fires fleet-wide on EV night charging, so in
    practice every adapter reports the same value — ``min()`` is defensive.
    ``None`` when no adapter is currently in LIMIT_DISCHARGE.
    """
    limits = [
        a._last_discharge_limit_w for a in (adapters or {}).values()
        if a.last_intent is BatteryIntent.LIMIT_DISCHARGE
        and a._last_discharge_limit_w is not None
        # (#1066) -1 is "no limit written" — an adapter with no limit entity
        # is asked to limit and cannot; it holds no cap to show.
        and a._last_discharge_limit_w >= 0
    ]
    return min(limits) if limits else None
