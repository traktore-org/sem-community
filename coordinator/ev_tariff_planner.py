"""Night EV charge planning: target-time deadline + tariff-optimized timing.

Pure, side-effect-free helpers shared by the coordinator. Kept out of
``coordinator.py`` so the deadline-scaling (#246) and tariff-cheap-window
(#247) logic can be unit-tested in isolation with plain primitives — no
HomeAssistant, no tariff provider, no coordinator instance required.

Two concerns, one decision per cycle (``plan_night_charge``):

* **Deadline (#246, Phase 2)** — "reach Min by HH:MM". From the remaining
  energy to the Min floor and the hours left to the deadline, compute the
  average current needed and clamp it to the charger's [min, max]. This is a
  *floor* the night controller applies on top of its peak-managed current; it
  also detects physically-impossible deadlines so the caller can warn.

* **Tariff (#247, Phase 3)** — when tariff-optimized is on, defer charging to
  the cheapest price window *as long as the Min floor can still be met by the
  deadline using only those cheap hours*. The Min floor is always guaranteed:
  if waiting for cheap hours would miss the deadline (or there is no price
  data), the planner charges now regardless of price.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Optional, Any, cast
from collections.abc import Callable, Sequence
from .price_view import LEVEL_RANK, answer_for_level  # (#1372)


@dataclass
class NightChargePlan:
    """Per-charger night-charging decision for one control cycle.

    Attributes:
        should_wait_for_cheap: Tariff mode wants to idle now and charge during a
            cheaper upcoming window (Min can still be met by the deadline).
        deadline_amps: Current floor (A) needed to reach Min by the deadline,
            clamped to [min_amps, max_amps]. 0 when nothing is owed.
        deadline_active: True when a finite deadline is driving ``deadline_amps``
            above the charger minimum (i.e. the gentle ramp should be overridden).
        reachable: False when Min cannot be reached by the deadline even at max
            current — caller should warn the user.
        next_cheap_start: Start of the next cheap window (for the card / status).
        deadline_dt: Resolved deadline as an absolute datetime.
        charge_end_dt: The last moment tonight can charge toward it
            (:func:`night_charge_end`).
        hours_to_deadline: Hours from ``now`` to ``charge_end_dt`` (>= 0).
        reason: Short human-readable explanation (logging / status).
    """

    should_wait_for_cheap: bool = False
    deadline_amps: int = 0
    # (#630) Peak-managed top-up rate: the plain night top-up runs at the
    # available peak headroom instead of creeping at Min — finish early,
    # free the window for lower-priority cheap-hours loads. 0 = no info
    # (caller falls back to the Min floor, pre-#630 behaviour).
    top_up_amps: int = 0
    deadline_active: bool = False
    reachable: bool = True
    should_warn_unreachable: bool = False
    next_cheap_start: Optional[datetime] = None
    deadline_dt: Optional[datetime] = None
    # (#1308) When this night's charging toward ``deadline_dt`` stops: the
    # departure, or the night window's end when the car leaves in the day
    # after it. ``hours_to_deadline`` counts to this moment.
    charge_end_dt: Optional[datetime] = None
    # (#1308) *Finish by departure*, after the night end: the floor keeps
    # charging to the departure, at day price, and nothing faster.
    # (#1415) It is the fallback: when the joint plan covers the car, its
    # cheapest blocks before the departure lead (``ev_overlay``).
    to_departure: bool = False
    # (#1415) The charger max this plan used: the config's, or the device's
    # own when lower. The departure wait counts only setpoints up to it.
    max_amps: int = 0
    # (#1415 review 3) The power model the floor was sized by: the measured
    # ``{amps: W/A}`` table on the phases this plan runs on (None: none
    # measured, or measured on another phase count) and the nameplate W/A.
    # The departure wait proves itself with this same model, because the
    # floor is what charges when a wait fails.
    wpa_table: Optional[dict[int, float]] = None
    watts_per_amp: float = 0.0
    hours_to_deadline: Optional[float] = None
    remaining_kwh: float = 0.0
    reason: str = ""


def resolve_deadline(now: datetime, target_time: Optional[str]) -> Optional[datetime]:
    """Resolve an ``HH:MM`` deadline to the next absolute datetime at/after now.

    Night charging spans midnight, so a 07:00 deadline set at 22:00 means 07:00
    *tomorrow*. If the time has already passed today, roll to tomorrow. Returns
    ``None`` for blank / malformed input (caller falls back to the night-end).

    DST (#274/M2): ``now`` is a zoneinfo-aware ``dt_util.now()``. ``.replace(hour=)``
    keeps the zoneinfo tzinfo (not a frozen offset), so the resolved deadline gets
    the offset for *its* wall-clock time, and the caller's ``(deadline - now)``
    subtraction converts both via their own UTC offsets — yielding the true elapsed
    hours across a DST fold/gap (e.g. 7 actual hours for 01:00→07:00 on a fall-back
    night, not the 6 a naive wall-clock subtraction would give). Locked by
    test_resolve_deadline_dst_fallback_is_actual_elapsed.
    """
    if not target_time:
        return None
    try:
        parts = str(target_time).split(":")
        h = int(parts[0])
        m = int(parts[1]) if len(parts) > 1 else 0
    except (ValueError, AttributeError, IndexError):
        return None
    candidate = now.replace(hour=h, minute=m, second=0, microsecond=0)
    if candidate <= now:
        candidate += timedelta(days=1)
    return candidate


def night_charge_end(departure: Optional[datetime],
                     window_end: Optional[datetime],
                     next_window_start: Optional[datetime],
                     finish_by_departure: bool = False,
                     need_end: Optional[datetime] = None) -> Optional[datetime]:
    """(#1308) The last moment a night can charge toward ``departure``.

    With *Finish by departure* on, that is the departure itself: charging
    goes on after the window's end at the deadline floor.

    Night charging stops at the window's end — sunrise or *Night latest
    end*, whichever comes first. After it the day rules apply: spare sun,
    and in Solar + cheapest hours a cheap hour at the minimum current. The
    night plan does not count on those, so a car that leaves in that day
    is planned for what the night gives by the window's end. Sizing the
    current, judging "reachable" or picking a cheap start against the
    departure itself counted hours with no night charge: @Elmardus's 80 %
    by 08:15 read as on track all night, and charging stopped at 07:00 with
    15.7 kWh still owed. The joint plan (``min(deadline, night_end)``) and
    ``_night_deliverable_kwh`` already stop at the window's end.

    A departure after the NEXT window opens is planned the same way (#1309):
    only tonight's hours count, so the end is ``min(departure, window_end)``
    — the rule of the joint plan. Future nights are not known (sunrise moves
    them), and the day hours before them are no charge time.
    ``next_window_start`` is kept for callers and no longer read.

    ``need_end`` (#1609): where a kWh need stops counting — the car's day
    rolls there and the need starts again (``departure.kwh_day_end``). No
    later end than that: hours after it serve the next day's need.
    """
    if departure is None or window_end is None or departure <= window_end:
        end = departure or window_end
    elif finish_by_departure:
        end = departure
    else:
        end = window_end
    if need_end is not None and end is not None and end > need_end:
        return need_end
    return end


def window_charge_end(departure: Optional[datetime],
                      window_start: Optional[datetime],
                      window_end: Optional[datetime],
                      finish_by_departure: bool = False,
                      need_end: Optional[datetime] = None) -> Optional[datetime]:
    """(#1308) :func:`night_charge_end` for the window that opens at
    ``window_start`` — the day preview's night. ``window_end`` may be the
    end of the night before (a preview made at night); the end that follows
    the start is used, and the next window opens a day after this one."""
    if window_start is None or window_end is None:
        return night_charge_end(departure, window_end, None, finish_by_departure,
                                need_end=need_end)
    while window_end <= window_start:
        window_end = window_end + timedelta(days=1)
    return night_charge_end(departure, window_end,
                            window_start + timedelta(days=1), finish_by_departure,
                            need_end=need_end)


def _measured_amps(wpa_table: dict[int, float], watts: float, watts_per_amp: float,
                   max_amps: int) -> int:
    """(#1415) The smallest setpoint whose measured draw reaches ``watts``;
    ``max_amps`` when none does. Above the measured range the nameplate
    stands, as everywhere (``predict_watts``)."""
    from .watts_per_amp import predict_watts
    for amps in range(1, int(max_amps) + 1):
        if predict_watts(wpa_table, amps, watts_per_amp) >= watts:
            return amps
    return int(max_amps)


def _hours_between(start: datetime, end: datetime) -> float:
    """Elapsed hours from ``start`` to ``end``, DST-correct (#274/M2).

    Python subtracts two aware datetimes that share the *same* tzinfo (e.g. both
    ``dt_util.now()``-zone) in wall-clock space, ignoring the UTC offset — so a
    fall-back night under-counts by the repeated hour (07:00−01:00 reads 6 h, not
    the true 7 h). Convert to UTC first when both are aware. Naive datetimes
    (unit tests) are subtracted directly.
    """
    if start.tzinfo is not None and end.tzinfo is not None:
        start = start.astimezone(timezone.utc)
        end = end.astimezone(timezone.utc)
    return (end - start).total_seconds() / 3600.0


def _is_expensive(level: Any) -> bool:
    """``PriceLevel`` or its string value → is this an hour to hold through?

    (#994) One vocabulary: ``price_signal`` owns which words are dear, so
    ``very_expensive`` cannot fall out of a tuple the way it did in
    ``surplus_controller``.
    """
    return answer_for_level(level).peak


_LEVEL_RANK = LEVEL_RANK      # (#1372) the price view's order of the words

#: (#994) An hour nobody priced is not a mid-priced hour. ``.get(..., 3)``
#: scored silence as NORMAL, so ``affordable_start`` would pick an unpriced
#: slot as though it were ordinary and book the charge there — "I could not
#: ask" spent as an answer, in the one place that commits money (#925).
UNPRICED_RANK = 10 ** 6


def _rank(level: Any) -> int:
    name = str(getattr(level, "value", level) or "").lower()
    if not name:
        return UNPRICED_RANK
    return _LEVEL_RANK.get(name, UNPRICED_RANK)


def affordable_start(now: datetime, deadline: datetime, need_kwh: float,
                     rate_kw: float, level_at: Callable[[datetime], Any], edges: Sequence[Any] = ()) -> Optional[datetime]:
    """(#967) When a cheap-hours charge that is not yet planned should start.

    Walks the hours between ``now`` and ``deadline`` and keeps the ones that
    are not EXPENSIVE (``level_at`` is the tariff provider's
    ``get_price_level_at`` — the same classification ``price_is_cheap`` fires
    on). Then, in the packer's own order (cheapest level first, earliest
    first — ``pack_night`` sorts by ``(price, start)``):

    1. the EARLIEST hour of the cheapest level available, if the non-expensive
       hours from there still deliver ``need_kwh`` at ``rate_kw`` — the start
       a user reading "cheapest hours" expects, with whatever slack the band
       leaves (00:00 for a 2.0TD valle, six hours for a five-hour charge);
    2. otherwise the LATEST start from which they still deliver it — the hold
       boundary, past which waiting would miss the floor;
    3. ``None`` when the non-expensive hours cannot deliver the floor at all —
       the caller then charges now, exactly as before this function existed.

    Never earlier than ``now``; whole minutes, because the plan strip and the
    card strip both drop seconds and must name the same moment. Pure: no
    clock, no provider, no config. The slot holding ``now`` contributes
    only what is left of it.

    (#1456) Hours are cut where the level changes inside them (``edges``,
    sorted, from ``day_ledger.tariff_edges``). 2.0TD and hourly spot
    markets change on the hour, but a calendar's off-peak may end at 06:30
    and a 15-minute market changes each quarter. Read at the hour's start,
    such an hour counted its dear half as cheap.
    """
    if need_kwh <= 0.0 or rate_kw <= 0.0 or deadline <= now:
        return None
    from .day_ledger import next_slot_end
    slots = []
    t = now
    while t < deadline:
        s_end = next_slot_end(t, deadline, 3600, edges)
        level = level_at(t)
        if s_end > t and not _is_expensive(level):
            slots.append((t, s_end, _rank(level)))
        t = s_end
    if not slots:
        return None
    need_h = need_kwh / rate_kw

    def _hours_from(start: datetime) -> float:
        return sum((e - max(s, start)).total_seconds() / 3600.0
                   for s, e, _ in slots if e > start)

    cheapest = min(r for _, _, r in slots)
    first_cheapest = next(s for s, _, r in slots if r == cheapest)
    if _hours_from(first_cheapest) + 1e-9 >= need_h:
        return first_cheapest.replace(second=0, microsecond=0)
    remaining_h = need_h
    for s_start, s_end, _ in reversed(slots):
        span_h = (s_end - s_start).total_seconds() / 3600.0
        if span_h >= remaining_h:
            latest = s_end - timedelta(hours=remaining_h)
            return cast("Optional[datetime]", latest.replace(second=0, microsecond=0))
        remaining_h -= span_h
    return None


def plan_night_charge(
    *,
    now: datetime,
    remaining_to_min_kwh: float,
    min_amps: int,
    max_amps: int,
    watts_per_amp: float,
    target_time: Optional[str] = None,
    night_end: Optional[str] = None,
    tariff_optimized: bool = False,
    peak_managed_amps: Optional[int] = None,
    level_at: Callable[[datetime], Any] | None = None,
    deadline_at: Optional[datetime] = None,
    night_start: Optional[str] = None,
    finish_by_departure: bool = False,
    night_over: bool = False,
    wpa_table: dict[int, float] | None = None,
    level_edges: Sequence[Any] = (),
    need_end: Optional[datetime] = None,
) -> NightChargePlan:
    """Decide this cycle's night-charging action for one charger.

    Args:
        now: Current local time.
        remaining_to_min_kwh: Energy still owed to reach the Min floor.
        min_amps / max_amps: Charger current limits.
        watts_per_amp: Effective W per A (phases x voltage, or measured).
        target_time: ``HH:MM`` user deadline ("reach Min by"), or None.
        deadline_at: The same deadline as a moment, which wins over
            ``target_time`` (#1023): a weekday departure can be more than a
            day away, which an ``HH:MM`` resolved from now cannot say.
        night_end: ``HH:MM`` night-window end, used as the deadline when no
            explicit ``target_time`` is set.
        night_start: ``HH:MM`` night-window start (#1308): tells a departure
            in the day after tonight (charging ends at ``night_end``) from
            one after the next night opens.
        finish_by_departure: (#1308) the charger's *Finish by departure*
            switch. On, the hours count to the departure itself, not to the
            night's end: charging goes on after it.
        night_over: (#1308) the caller is in the hours after the night end
            and before the departure. With the switch on, the deadline then
            FORCES the floor that just makes the departure, and there is no
            faster top-up rate: every amp is bought at day price.
        tariff_optimized: Whether the user opted into tariff-timed
            charging. Post-retirement (#638 one-gate C3) it gates ONLY the
            unreachable warning: the WHEN comes from the joint plan's
            blocks via the overlay, never from this pure function.
        wpa_table: (#1415) the charger's measured ``{amps: W/A}`` table.
            After the night end (``to_departure``) the floor's current is
            the smallest setpoint whose MEASURED draw gives the watts
            needed: at 690 W/A a 12 A floor bought 7.5 kW, and the current
            had to rise in the last half hour. The night is unchanged. The
            caller passes it only when it was measured on the phases
            ``watts_per_amp`` counts; the plan keeps both (review 3).
        level_edges: (#1456) where the tariff changes inside an hour,
            sorted (``day_ledger.tariff_edges``), so ``affordable_start``
            does not read a half-dear hour by its start.
        peak_managed_amps: Realistic current (A) the charger can sustain under
            the peak limit given expected (average) home consumption, clamped to
            [min, max]. This is the rate non-forcing night charging actually runs
            at — the wait/reachability math uses it instead of ``max_amps`` so the
            planner doesn't wait for a cheap window it can't fill at the peak-
            limited rate and then miss Min (#274/C1). ``None`` ⇒ assume max
            (pre-#274 behaviour, no peak awareness).

    Returns:
        A populated :class:`NightChargePlan`.
    """
    plan = NightChargePlan(max_amps=int(max_amps))
    plan.remaining_kwh = max(0.0, remaining_to_min_kwh)
    watts_per_amp = max(1.0, watts_per_amp)
    plan.watts_per_amp = watts_per_amp
    plan.wpa_table = dict(wpa_table) if wpa_table else None

    explicit_deadline = deadline_at or resolve_deadline(now, target_time)
    night_end_dt = resolve_deadline(now, night_end)
    deadline = explicit_deadline or night_end_dt
    plan.deadline_dt = deadline
    # (#1308) Every hour below is an hour this night can charge in. The
    # next window opens after THIS window's end, wherever ``now`` is.
    charge_end = night_charge_end(
        deadline, night_end_dt,
        resolve_deadline(night_end_dt or now, night_start),
        finish_by_departure, need_end=need_end)
    plan.charge_end_dt = charge_end
    plan.to_departure = bool(
        finish_by_departure and night_over and explicit_deadline is not None)

    # A deadline only *forces* current (overriding the gentle ramp / peak limit)
    # and warns when the user set one TIGHTER than the night-window end. A
    # deadline at/after the window end adds no constraint over normal
    # peak-managed night charging — so the default (charge-by == window end)
    # leaves existing behaviour completely unchanged (#246 review: no surprise
    # peak overshoot for users who never set a deadline).
    is_forcing = bool(
        explicit_deadline is not None
        and night_end_dt is not None
        and explicit_deadline < night_end_dt - timedelta(minutes=5)
    ) or plan.to_departure

    # Nothing owed → no deadline pressure, no tariff wait.
    if remaining_to_min_kwh <= 0.1:
        plan.reason = "min floor already met"
        return plan

    hours_left = None
    if charge_end is not None:
        hours_left = max(0.0, _hours_between(now, charge_end))
        plan.hours_to_deadline = round(hours_left, 2)

    # Effective charge rate (#274/C1). A forcing deadline overrides the peak
    # limit and charges at the charger max; otherwise night charging is
    # peak-managed, so the realistic sustained rate is bounded by the peak
    # headroom (peak_managed_amps, derived from average home consumption).
    # Sizing the wait/reachability math at max_amps while charging is actually
    # peak-capped is what let the planner wait for a cheap window and then miss
    # Min. peak_managed_amps is None ⇒ no peak info ⇒ assume max (pre-#274).
    max_rate_kw = max_amps * watts_per_amp / 1000.0
    pm_amps = max_amps if peak_managed_amps is None else max(min_amps, min(max_amps, int(peak_managed_amps)))
    peak_rate_kw = pm_amps * watts_per_amp / 1000.0
    # (#630) the plain top-up charges at the peak-managed headroom rate when
    # known; without peak info keep the legacy Min-floor creep (0 = unset).
    plan.top_up_amps = pm_amps if peak_managed_amps is not None else 0
    if plan.to_departure:
        plan.top_up_amps = 0
    effective_rate_kw = max_rate_kw if is_forcing else peak_rate_kw

    # --- Deadline scaling (#246) ---------------------------------------------
    if hours_left is not None and hours_left > 0:
        required_w = remaining_to_min_kwh * 1000.0 / hours_left
        required_amps = math.ceil(required_w / watts_per_amp)
        if plan.to_departure and wpa_table:
            required_amps = max(required_amps, _measured_amps(
                wpa_table, required_w, watts_per_amp, max_amps))
        plan.deadline_amps = max(min_amps, min(max_amps, required_amps))
        plan.deadline_active = (
            (is_forcing and required_amps > min_amps) or plan.to_departure)
        # Reachable at the rate we'll ACTUALLY charge: max when forcing (peak
        # overridden), peak-managed otherwise. Computed on both paths now so a
        # peak-limited window that can't deliver Min surfaces a warning instead
        # of silently under-charging (#274/C1).
        plan.reachable = (
            (remaining_to_min_kwh / effective_rate_kw) <= hours_left + 1e-6
            if effective_rate_kw > 0 else False
        )
    elif is_forcing and hours_left is not None and hours_left <= 0:
        # Explicit deadline has arrived/passed and Min not met — charge hard now.
        plan.deadline_amps = max_amps
        plan.deadline_active = True
        plan.reachable = False
        plan.reason = "deadline reached, min not met — charging at max"
    else:
        plan.deadline_amps = 0  # no forcing deadline configured

    if not plan.reachable and not plan.reason:
        plan.reason = (
            f"deadline unreachable: need {remaining_to_min_kwh:.1f}kWh in "
            f"{hours_left:.1f}h at {effective_rate_kw:.1f}kW"
            + ("" if is_forcing else " (peak-limited — raise peak limit or set an earlier deadline)")
        )

    # (#638 one-gate C3) The private cheap-window SELECTOR is retired: the
    # joint plan's blocks are the night's WHEN, and the plan-gate overlay in
    # the coordinator overwrites ``should_wait_for_cheap`` / ``next_cheap_start``
    # whenever the gate covers the car.
    #
    # (#967) What C3 also removed, unintentionally, was every tariff opinion
    # the FALLBACK had. An uncovered night — a verdict of ``yields`` because
    # the charger's 6 A minimum is wider than a 3.5 kW peak headroom, a stale
    # stamp, a car the plan never saw — started at the window open. Under a
    # Spanish 2.0TD that is the most expensive hour of the night, with nine
    # cheaper ones still ahead of a 06:00 deadline (@alexmc1510, #966). A
    # cheap-hours mode holds through an EXPENSIVE hour while the non-expensive
    # hours before the deadline can still deliver the floor at the rate the
    # charge will actually run. Seniority mirrors ``ev_overlay``: a forcing
    # deadline or an unreachable floor is never held back, and the overlay
    # still wins whenever the gate covers the car. (#1415) Only the overlay
    # may hold the departure floor after the night end: it has the plan's
    # blocks and checks the even floor can still land after the wait.
    if (tariff_optimized and level_at is not None and charge_end is not None
            and plan.reachable and not plan.deadline_active):
        start = affordable_start(
            now, charge_end, remaining_to_min_kwh, effective_rate_kw, level_at,
            level_edges)
        if start is not None and start > now and _is_expensive(level_at(now)):
            plan.should_wait_for_cheap = True
            plan.next_cheap_start = start
            plan.reason = (
                "cheap-hours mode: holding through an expensive hour — "
                f"{remaining_to_min_kwh:.1f} kWh still lands by "
                f"{charge_end:%H:%M} from {start:%H:%M}")

    # Only warn the user when they opted into deadline/tariff behaviour (#274/C1):
    # a plain default-deadline night charge that simply can't finish within the
    # window at the peak limit shouldn't nag users who never set a deadline.
    plan.should_warn_unreachable = (not plan.reachable) and (is_forcing or tariff_optimized)

    if not plan.reason:
        plan.reason = ("finishing by departure after the night end"
                       if plan.to_departure else "night charging")
    return plan
