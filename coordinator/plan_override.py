"""#1085 Part B — one-off plan overrides.

Modes persist by design (``battery_mode``, a charger's ``charge_mode``) —
nothing auto-reverts them. A user who says "don't charge tonight" wants
THAT NIGHT changed, not the standing mode, and wants it to still be true
after an HA restart (nobody re-sets it at 2am). This module is the
storage + expiry + per-device translation for that one-off: pure,
hass-free, unit-testable — the same contract as ``curtailment.py``.

One override per device at a time; setting a new one replaces the old.
``action`` is one of ``ACTIONS``. Only ``skip`` and ``force`` are acted on
today, by battery, charger and load alike, each riding the EXISTING road
(``_decide_battery``'s ``mode == "off"/"force_charge"``, the same
``ChargerIntent.DISABLE``/``CHARGE_MAX`` the charger already knows; for a
load (#1321) one precedence clause, 3e, in
``compute_load_intent``) — no new actuation path. A load acts on one only in
Smart (surplus) mode, and the peak shed, the daily cap, the device's own
stop, its own run (Legionella) and vacation still win. Since #1335 the
three layers are the only load engine, so the load clause acts on every
install (observer mode withholds it). ``cap`` and ``move``
are accepted and stored (so a later part never needs a storage migration)
but no decider reads them yet; they stay inert until a part that needs them
(``cap`` wants an amps-clamp path; ``move`` wants #1087's calendar data).
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Mapping, Optional

from . import reason_codes as RC
from . import charger_owner as _SRC  # (#1462) precedence names live in the owner
from .charger_types import ChargerIntent, rewrite

#: The four action words a stored override may carry. Only "skip" and
#: "force" are consumed by a decider today — see the module docstring.
ACTIONS = ("skip", "cap", "move", "force")

#: One-off means one day at most — the service schema, the voice intents
#: and the calendar-derived skip all stop here, and a stored entry past it
#: is dropped on load.
MAX_OVERRIDE_MINUTES = 24 * 60



@dataclass(frozen=True)
class PlanOverride:
    device_id: str
    action: str
    expires_at: datetime
    """Wall-clock, tz-aware — survives an HA restart (unlike the monotonic
    ``_cooldown_until``/``_giveup_backoff_until`` timers elsewhere)."""
    value: Optional[float] = None
    set_at: Optional[datetime] = None
    #: (#1381 D31) The user's own "Now" (the charger's mode select, the
    #: card's Now, or the service with ``user_now``). Only this lifts a
    #: standing Off or a pause; a ``force`` from anywhere else does not, and
    #: no ``value`` can stand in for it.
    user_now: bool = False
    #: (#1381 D30) A charger ``force`` set while its car is away waits for
    #: the plug-in: ``started`` turns True on the first cycle the car is
    #: known to be there. Only a STARTED force ends on a known unplug.
    started: bool = True
    #: minutes a waiting force runs once the car is in (relative end)
    minutes: Optional[int] = None
    #: the user chose a clock time: the end stays that time
    fixed_end: bool = False


def set_override(
    overrides: Mapping[str, PlanOverride], device_id: str, action: str,
    expires_at: datetime, now: datetime, value: Optional[float] = None,
    *, user_now: bool = False, started: bool = True,
    minutes: Optional[int] = None, fixed_end: bool = False,
) -> Dict[str, PlanOverride]:
    """A new dict with ``device_id``'s override set, replacing any prior
    one. Raises ``ValueError`` on a bad action or an expiry not in the
    future — the service handler turns that into a refusal the user
    reads, same shape as ``BoostRefused``."""
    if action not in ACTIONS:
        raise ValueError(f"not an action: {action!r} (one of {ACTIONS})")
    # Real time, not wall clock: across a DST change the same-zone
    # subtraction is an hour off.
    expires_at = expires_at.astimezone(timezone.utc)
    now = now.astimezone(timezone.utc)
    if expires_at <= now:
        raise ValueError("expiry must be in the future")
    if expires_at - now > timedelta(minutes=MAX_OVERRIDE_MINUTES):
        raise ValueError(f"an override holds at most {MAX_OVERRIDE_MINUTES} minutes")
    out = dict(overrides)
    out[device_id] = PlanOverride(
        device_id=device_id, action=action, expires_at=expires_at,
        value=value, set_at=now, user_now=bool(user_now and action == "force"),
        started=bool(started), minutes=minutes, fixed_end=bool(fixed_end))
    return out


def clear_override(
    overrides: Mapping[str, PlanOverride], device_id: str,
) -> Dict[str, PlanOverride]:
    """A new dict with ``device_id``'s override removed, if any."""
    out = dict(overrides)
    out.pop(device_id, None)
    return out


def active_override(
    overrides: Mapping[str, PlanOverride], device_id: str, now: datetime,
) -> Optional[PlanOverride]:
    """The device's override, or ``None`` when there is none or it has
    expired. A pure read — does not purge; ``purge_expired`` does that
    once per cycle so every reader this cycle sees the same answer."""
    rec = overrides.get(device_id)
    if rec is None or rec.expires_at <= now:
        return None
    return rec


def purge_expired(
    overrides: Mapping[str, PlanOverride], now: datetime,
) -> Dict[str, PlanOverride]:
    """A new dict with every expired entry dropped. Call once per cycle,
    before any ``active_override`` read, so a device whose override just
    lapsed is seen as clear everywhere this cycle — and so the persisted
    store does not grow forever."""
    return {k: v for k, v in overrides.items() if v.expires_at > now}


def serialize(overrides: Mapping[str, PlanOverride]) -> Dict[str, Dict[str, Any]]:
    """JSON-safe shape for ``SEMStorage.set_plan_overrides`` — datetimes
    as ISO strings."""
    out: Dict[str, Dict[str, Any]] = {}
    for device_id, rec in overrides.items():
        out[device_id] = {
            "action": rec.action,
            "expires_at": rec.expires_at.isoformat(),
            "value": rec.value,
            "set_at": rec.set_at.isoformat() if rec.set_at else None,
            "user_now": bool(rec.user_now),
            "started": bool(rec.started),
            "minutes": rec.minutes,
            "fixed_end": bool(rec.fixed_end),
        }
    return out


def deserialize(raw: Any) -> Dict[str, PlanOverride]:
    """The reverse of ``serialize``. A malformed entry is dropped, never
    raised — a bad stash loses that one override, not the whole cycle
    (the ``_restore_energy_plan`` discipline: ``tests/test_...`` aside,
    this is read on every HA start, so it must never crash startup)."""
    out: Dict[str, PlanOverride] = {}
    if not isinstance(raw, dict):
        return out
    for device_id, entry in raw.items():
        try:
            if not isinstance(entry, dict):
                continue
            action = str(entry.get("action"))
            if action not in ACTIONS:
                continue
            expires_at = datetime.fromisoformat(str(entry["expires_at"]))
            set_at_raw = entry.get("set_at")
            set_at = datetime.fromisoformat(str(set_at_raw)) if set_at_raw else None
            # A naive stamp cannot be compared with the tz-aware clock; one
            # in the stash would raise on every cycle. Drop it here.
            if expires_at.tzinfo is None or (set_at is not None and set_at.tzinfo is None):
                continue
            if set_at is not None and (expires_at.astimezone(timezone.utc)
                                       - set_at.astimezone(timezone.utc)) > timedelta(
                    minutes=MAX_OVERRIDE_MINUTES):
                continue
            value = entry.get("value")
            mins = entry.get("minutes")
            out[str(device_id)] = PlanOverride(
                device_id=str(device_id), action=action, expires_at=expires_at,
                value=float(value) if value is not None else None, set_at=set_at,
                user_now=bool(entry.get("user_now", False)) and action == "force",
                started=bool(entry.get("started", True)),
                minutes=int(mins) if mins is not None else None,
                fixed_end=bool(entry.get("fixed_end", False)))
        except (KeyError, TypeError, ValueError):
            continue
    return out


# ─── Per-device translation — where the override dictates the action ───

def apply_to_battery_config(
    overrides: Mapping[str, PlanOverride], battery_id: str,
    pbc: Mapping[str, Any], now: datetime,
) -> Dict[str, Any]:
    """Rewrite this battery's config BEFORE ``BatteryView`` is built: the
    override rides the existing ``battery_mode`` road, so
    ``_decide_battery`` needs no new branch. A battery already ``off``
    stays hands-off — a standing user opt-out outranks a one-off. Returns
    a NEW dict; the input is never mutated."""
    rec = active_override(overrides, battery_id, now)
    if rec is None:
        return dict(pbc)
    if str(pbc.get("battery_mode", "auto") or "auto").lower() == "off":
        return dict(pbc)
    new_mode = {"skip": "off", "force": "force_charge"}.get(rec.action)
    if new_mode is None:
        return dict(pbc)  # cap / move: not yet consumed for batteries
    return {**pbc, "battery_mode": new_mode}


def charger_mode_for(
    overrides: Mapping[str, PlanOverride], charger_id: str,
    mode: str, now: datetime,
) -> str:
    """The charge mode ``decide()`` should run with. A ``force`` override
    is a MODE INPUT (``always_max``), so every safety layer inside
    ``decide()`` still wins: hands-off, max-SOC stop, disconnected car,
    peak clamp and peak EMERGENCY. A charger in ``off`` stays hands-off —
    a standing opt-out outranks a one-off, the same as for batteries."""
    rec = active_override(overrides, charger_id, now)
    if rec is None or rec.action != "force":
        return mode
    if str(mode).lower() == "off" and not is_user_now(rec):
        return mode
    return "always_max"


def is_user_now(rec: Optional[PlanOverride]) -> bool:
    """(#1381 D20) Is this the user's own "Now" (the mode select), not a
    plan or service ``force``?"""
    return (rec is not None and rec.action == "force"
            and bool(getattr(rec, "user_now", False)))


def end_now_on_unplug(
    overrides: Mapping[str, PlanOverride], charger_id: str,
    car_absent: Optional[bool], now: Optional[datetime] = None,
) -> Dict[str, PlanOverride]:
    """(#1381 D22/D30) A charger ``force`` follows its car.

    * Set while the car is away, it WAITS (``started`` False): a known
      unplug does not end it. The first cycle the car is known to be in
      starts it — a relative Now counts its minutes from then, a chosen
      clock time keeps that time.
    * Once started, a KNOWN unplug (``car_absent is True``) ends it: the
      next car plugged in never inherits full power. An unknown plug state
      ends and starts nothing.

    Returns ``overrides`` itself when nothing changes."""
    rec = overrides.get(charger_id) if isinstance(overrides, Mapping) else None
    if rec is None or rec.action != "force":
        return overrides  # type: ignore[return-value]  # the callers hand in a dict
    if not getattr(rec, "started", True):
        if car_absent is False:
            expires = rec.expires_at
            if not rec.fixed_end and rec.minutes and now is not None:
                expires = (now.astimezone(timezone.utc)
                           + timedelta(minutes=int(rec.minutes)))
            out = dict(overrides)
            out[charger_id] = replace(rec, started=True, expires_at=expires)
            return out
        return overrides  # type: ignore[return-value]  # the callers hand in a dict
    if car_absent is not True:
        return overrides  # type: ignore[return-value]  # the callers hand in a dict
    return clear_override(overrides, charger_id)


def skips_charger(
    overrides: Mapping[str, PlanOverride], charger_id: str, now: datetime,
) -> bool:
    """(#1402) Does a one-off ``skip`` hold for this charger now? The night
    state reads it: "waiting for cheap" is not true on a night the user
    skipped."""
    rec = active_override(overrides, charger_id, now)
    return rec is not None and rec.action == "skip"


def apply_to_charger_decision(
    overrides: Mapping[str, PlanOverride], charger_id: str,
    decision: Any, now: datetime,
) -> Any:
    """Label and stop, after ``decide(view)``. ``skip`` turns a decision
    that would CHARGE into an explicit DISABLE; idle and
    hands-off decisions pass through, so a skip never commands a charger
    SEM is not driving. ``force`` already ran inside ``decide()`` (see
    ``charger_mode_for``); here an unclamped CHARGE_MAX only gets the
    override's reason line. ``cap``/``move``: not yet consumed."""
    rec = active_override(overrides, charger_id, now)
    if rec is None:
        return decision
    until = _clock(rec, now)
    charging = decision.intent in (ChargerIntent.CHARGE_AT_AMPS,
                                   ChargerIntent.CHARGE_MAX)
    if rec.action == "skip" and charging:
        return rewrite(
            decision, intent=ChargerIntent.DISABLE, commanded_amps=0,
            budget_w=0.0, bridgeable=False, safety_stop=True,
            source=_SRC.SRC_PLAN_SKIP, klass=_SRC.CommandClass.USER,   # (#1381) CommandClass.USER
            reason=f"plan override — stopped until {until} — {decision.reason}",
            reason_code=RC.CHARGER_PLAN_OVERRIDE_STOP,
            reason_params={"time": until},
        )
    if (rec.action == "force" and decision.intent is ChargerIntent.CHARGE_MAX
            and not decision.capped_by_limit):
        return rewrite(
            decision,
            reason=f"plan override — forced to charge until {until} — {decision.reason}",
            reason_code=RC.CHARGER_PLAN_OVERRIDE_RUN,
            reason_params={"time": until},
        )
    return decision


def status_payload(
    overrides: Mapping[str, PlanOverride], device_id: str, now: datetime,
) -> Optional[Dict[str, Any]]:
    """Diagnose/card data for a device with an active override, or
    ``None``: ``{"action", "until"}``, ``until`` in the ``%H:%M``
    convention ``decide_battery.py`` already uses. Structured, not a
    sentence — the card turns ``action`` into its own
    ``why_reason_charger_plan_override_<stop|run>`` text; Diagnose
    reads the two fields directly."""
    rec = active_override(overrides, device_id, now)
    if rec is None:
        return None
    return {"action": rec.action, "until": _clock(rec, now)}


def _clock(rec: PlanOverride, now: datetime) -> str:
    """(#1321) The end as ``HH:MM`` on the caller's clock. The stored
    stamp is UTC (``set_override``), so printing it as is read an hour or
    two early in Europe; ``now`` carries the local zone."""
    tz = now.tzinfo or timezone.utc
    return f"{rec.expires_at.astimezone(tz):%H:%M}"
