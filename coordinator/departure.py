"""(#1023) When a charger's car leaves: one answer for every reader.

The charge-by time was read in seven places, and for a charger WITHOUT a time
of its own they did not agree. The card, the night plan and the EV-day
boundary fell back to the global time (the primary charger's, mirrored there
by #255) or 07:00. The energy plan's demand and the night-deliverable window
fell back to the end of the night window instead, so a car the card said was
due at 07:00 was planned to 09:00 on a night window ending then. The plan's
change signature saw an empty string.

Every reader now asks here. ``departure_hhmm`` is the charger's own time of
day — the default its weekdays fall back to, and the boundary its EV day
rolls at. ``departure_for`` is the next departure after now, weekday
included (A1): a charger may leave at a different time on each day of the
week (``ev_departure_by_weekday``, ``mon`` … ``sun`` → ``HH:MM`` or empty),
and a day left empty leaves at the default. Once a kWh target's EV day has
rolled, today's departure is the closed day's, and the next one counts
(#1609).
"""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any, Dict, Mapping, Optional, cast

from ..consts.core import DEFAULT_EV_TARGET_TIME
from ..consts.ev_charge_modes import charger_target_type
from .ev_tariff_planner import resolve_deadline

#: ``datetime.weekday()`` order.
WEEKDAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
WEEKDAY_KEY = "ev_departure_by_weekday"


def _hm(value: Any) -> Optional[tuple[Any, ...]]:
    """``(hour, minute)`` of an ``HH:MM`` that names a time of day, else
    None. What the ``Charge by`` entity writes; "25:00" is no time."""
    if value is None or isinstance(value, bool):
        return None
    try:
        parts = str(value).split(":")
        h = int(parts[0])
        m = int(parts[1]) if len(parts) > 1 else 0
    except (ValueError, IndexError):
        return None
    if 0 <= h <= 23 and 0 <= m <= 59:
        return h, m
    return None


def departure_hhmm(charger_cfg: Optional[Mapping[str, Any]],
                   config: Optional[Mapping[str, Any]]) -> str:
    """The charger's departure time of day: its own ``ev_target_time``, else
    the global one, else 07:00. A blank or unreadable value is not a time and
    passes to the next."""
    for source in (charger_cfg or {}, config or {}):
        value = source.get("ev_target_time")
        if _hm(value) is not None:
            return str(value)
    return DEFAULT_EV_TARGET_TIME


def weekday_departures(charger_cfg: Optional[Mapping[str, Any]]) -> Dict[str, str]:
    """The days that leave at a time of their own, ``{"mon": "06:15"}``.
    Empty, unreadable or unknown entries are left out — those days leave at
    the default."""
    raw = (charger_cfg or {}).get(WEEKDAY_KEY)
    if not isinstance(raw, Mapping):
        return {}
    return {day: str(raw[day]) for day in WEEKDAYS
            if day in raw and _hm(raw[day]) is not None}


def departure_signature(charger_cfg: Optional[Mapping[str, Any]],
                        config: Optional[Mapping[str, Any]],
                        calendar_next: Optional[datetime] = None) -> tuple[Any, ...]:
    """What the departure is configured to: changes when the user edits a
    time, not as the clock passes one. ``calendar_next`` (#1087) — the
    calendar's own next-event start, pre-fetched by the coordinator —
    folds in too, so a changed or newly-seen event re-triggers planning
    the same way an edited time does."""
    return (departure_hhmm(charger_cfg, config),
            tuple(sorted(weekday_departures(charger_cfg).items())),
            calendar_next.isoformat() if calendar_next else None)


def departure_for(charger_cfg: Optional[Mapping[str, Any]], now: datetime,
                  config: Optional[Mapping[str, Any]],
                  calendar_next: Optional[datetime] = None,
                  for_need: bool = True) -> datetime:
    """The departure the charger's car charges toward: today's, if it is
    still ahead and today's car day has not rolled yet, else tomorrow's —
    each day at its weekday's time, or the default. So a night plan made on
    Sunday evening plans for Monday morning.

    (#1609) A kWh "At least" is counted on the car's day, which rolls at
    the default (``departure_hhmm``); its need starts again there. A weekday
    time later than the default belongs to the day that just closed: the
    night before charged for it. So from the roll on, that need is for
    tomorrow's departure. Saturday 07:14 with the day rolling at 07:00 gave
    the 07:00 plan 14 minutes for the new day's 20 kWh, and it placed
    nothing. A % target has no day: its need is the car's level, so today's
    departure counts until it passes. ``for_need=False`` asks for the car's
    next departure itself (the voice "until departure"), day or no day.

    ``calendar_next`` (#1087) — a calendar entity's next event, pre-fetched
    by the coordinator (this function stays sync and hass-free) — wins over
    the weekday table when it is still ahead of ``now``. A calendar with no
    event, or one already past, falls through to the existing chain exactly
    as if no calendar were configured.

    Wall-clock arithmetic on a zone-aware ``now``, like ``resolve_deadline``
    (#274/M2): the departure gets the offset of its own wall time across a
    DST change."""
    if calendar_next is not None and calendar_next > now:
        return calendar_next
    default = departure_hhmm(charger_cfg, config)
    by_day = weekday_departures(charger_cfg)
    rh, rm = cast("tuple[int, int]", _hm(default))
    # The same boundary as the charger's day counter
    # (``get_current_meter_day_offset_based``): at the default, the new day.
    rolled = (for_need and charger_target_type(config, charger_cfg) != "soc"
              and now >= now.replace(hour=rh, minute=rm, second=0,
                                     microsecond=0))
    for offset in (0, 1):
        if offset == 0 and rolled:
            continue
        day = now + timedelta(days=offset)
        h, m = cast("tuple[int, int]", _hm(by_day.get(WEEKDAYS[day.weekday()], default)))
        candidate = day.replace(hour=h, minute=m, second=0, microsecond=0)
        if candidate > now:
            return candidate
    # Tomorrow's departure is always after now; kept for the type checker.
    return resolve_deadline(now, default)  # type: ignore[return-value]  # never reached: tomorrow is always after now


def kwh_day_end(charger_cfg: Optional[Mapping[str, Any]], now: datetime,
                config: Optional[Mapping[str, Any]]) -> Optional[datetime]:
    """(#1609) When a kWh "At least" stops counting: the car's day rolls at
    the default (``departure_hhmm``) and its need starts again. A charge
    counted past it is counted for the next day. None for a % target: its
    need is the car's level, with no day."""
    if charger_target_type(config, charger_cfg) == "soc":
        return None
    return resolve_deadline(now, departure_hhmm(charger_cfg, config))


#: (#1023 A3) The late charge right before departure, per charger: 0 is off,
#: 120 minutes the most a night gives it.
LATE_CHARGE_KEY = "ev_late_charge_min"
LATE_CHARGE_MAX_MIN = 120


def late_charge_s(charger_cfg: Optional[Mapping[str, Any]]) -> int:
    """How long before the departure the late charge starts, in seconds."""
    try:
        minutes = float((charger_cfg or {}).get(LATE_CHARGE_KEY) or 0)
    except (TypeError, ValueError):
        return 0
    if minutes != minutes:  # NaN
        return 0
    return int(max(0.0, min(float(LATE_CHARGE_MAX_MIN), minutes)) * 60)
