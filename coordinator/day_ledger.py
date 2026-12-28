"""#638 day horizon — the day expressed as ledger slots.

One mind, no second engine (rule: "even with dayplanner"): the DAY is
translated into the ``LedgerSlot`` shape the night packer already
understands, and ``build_night_ledger`` + ``pack_night`` run unchanged
over it. Two slot flavours:

* **surplus hours** — expected solar exceeds the expected home draw by
  more than the margin. The sun is free but finite: ``price 0``,
  ``level_cheap True``, ``cap_override_w = surplus`` (the slot's whole
  grant budget is the surplus power), ``home_w 0`` — the house runs on
  the same sun, so it must not also drain the ledger's battery walk.
* **deficit hours** — the house draws the difference. The slot prices at
  the SAME tariff provider the night packer reads (never a parallel price
  path — the second-channel sin), the NET home draw rides the normal
  battery-then-meter walk, and the grid cap derives from the peak limit
  exactly as at night.

The hourly solar curve is synthesized from the scalar day total with the
sine-shape model ``forecast_tracker`` already trusts (low mornings, noon
peak, integral == the day total) — the forecast integrations publish day
totals, not curves.

Pure: no clock reads, no I/O, no Home Assistant imports. Every world
input arrives as a value or a callable.
"""
from __future__ import annotations

import math
from bisect import bisect_right
from datetime import datetime, timedelta, timezone
from typing import Any, TYPE_CHECKING
from collections.abc import Callable, Sequence

from .energy_planner import LedgerSlot
from .price_view import PriceView

if TYPE_CHECKING:
    pass

# Below this computed surplus a "free window" is forecast noise, not a
# plannable window — mirrors the delta-guard instinct on the EV side.
DEFAULT_SURPLUS_MARGIN_W = 200.0


def _curve_fraction(t: datetime, sunrise: datetime, sunset: datetime) -> float:
    """Fraction of the day's solar produced by ``t`` — the sine integral
    (1 − cos(π·x/T))/2, the same shape ``forecast_tracker`` uses."""
    daylight_s = (sunset - sunrise).total_seconds()
    if daylight_s <= 0:
        return 0.0
    x = (t - sunrise).total_seconds()
    if x <= 0:
        return 0.0
    if x >= daylight_s:
        return 1.0
    return (1 - math.cos(math.pi * x / daylight_s)) / 2


def expected_solar_kwh_between(t0: datetime, t1: datetime, *, day_kwh: float,
                               sunrise: datetime, sunset: datetime) -> float:
    """Expected solar energy in ``[t0, t1)`` from the day total and the
    sine shape. Zero outside daylight, integral over the whole day equals
    ``day_kwh``."""
    if day_kwh <= 0 or t1 <= t0:
        return 0.0
    return day_kwh * (_curve_fraction(t1, sunrise, sunset)
                      - _curve_fraction(t0, sunrise, sunset))


#: (#1533) Past this share of the day's curve the rest is no longer scaled.
REST_SCALED_UNTIL = 0.97


def rest_of_day_fraction(now: datetime, *, sunrise: datetime,
                         sunset: datetime) -> float:
    """(#1533) The share of the day's sun still to come at ``now``, on the
    plan's curve. A forecast with no "left today" figure is estimated with
    this, so the estimate and the plan that reads it agree."""
    return 1.0 - _curve_fraction(now, sunrise, sunset)


def day_total_for_rest(left_kwh: float, now: datetime, *,
                       sunrise: datetime, sunset: datetime) -> float:
    """(#1533) The whole day's kWh for which ``left_kwh`` is the rest.

    A forecast says what is LEFT today. ``build_day_slots`` and
    ``expected_solar_kwh_between`` take the day's TOTAL and hand a window
    its share of the curve. Passing the rest as the total cuts it down a
    second time: at noon the plan held half the sun that was left. This is
    the one conversion; the window from ``now`` to sunset then holds
    ``left_kwh`` again.

    Zero once the curve is past :data:`REST_SCALED_UNTIL` (review): in the
    day's last stretch at most 3 % of its sun is left, and a reading that
    is one poll old would be squeezed into those minutes as a surplus that
    is not there (0.3 kWh read at 16:00 became 2.5 kW at 16:39)."""
    try:
        left = float(left_kwh)
    except (TypeError, ValueError):
        return 0.0
    if not left > 0 or sunset <= sunrise:
        return 0.0
    done = _curve_fraction(now, sunrise, sunset)
    if done >= REST_SCALED_UNTIL:
        return 0.0
    return left / (1.0 - done)


def build_day_slots(*, start: datetime, end: datetime, day_kwh: float,
                    sunrise: datetime, sunset: datetime,
                    home_w_at: Callable[[datetime], float | None], price_at: Callable[[Any], float | None], level_cheap_at: Callable[[datetime | None], bool],
                    rate_cheap_at: Callable[[Any], bool] | None = None,
                    surplus_margin_w: float = DEFAULT_SURPLUS_MARGIN_W,
                    export_rate: Any = 0.0,
                    co2_at: Callable[[Any], Any] | None = None,
                    step_s: int = 3600,
                    export_known: bool = False,
                    level_peak_at: Callable[[Any], bool] | None = None,
                    edges: Sequence[Any] = ()) -> list[Any]:
    """Tile ``[start, end)`` into day-shaped ``LedgerSlot``s.

    ``home_w_at(t)`` — expected home draw (the predictor's hourly profile
    with the flat fallback, same as the night collector). ``price_at(t)``
    / ``level_cheap_at(t)`` — the SAME tariff accessors the night slots
    are built from; a raising provider degrades to an honestly unpriced
    slot, exactly like the night path.

    ``rate_cheap_at(t)`` (#1310) — is the hour at the tariff's cheap rate?
    Fills ``LedgerSlot.tariff_cheap``, the word the card's band reads.
    ``level_cheap_at`` is execution's word, which refuses a day that holds
    one rate (#994). ``None`` = the same answer as ``level_cheap_at``
    (``rate_cheap_fn`` gives ``None`` for a tariff with no rate word).

    ``export_rate`` (#755) — what a kWh earns if it leaves the property, and
    therefore what consuming it here costs. Pricing a surplus slot at zero
    made the sun win every comparison by fiat; at the feed-in rate the
    preference becomes economic and can correctly LOSE to a night hour that
    is cheaper than the feed-in. Left at 0 the sun is free again, which is
    also right: with no export tariff, exporting earns nothing.

    (#1162) ``export_rate`` may also be a function of the slot start, like
    ``price_at``: a live feed-in tariff pays a different rate each hour, and
    a single number priced every surplus slot at a rate the user is not
    paid. A plain number still means one rate all day.

    ``export_known`` (#1411) — did the user give SEM an export price?
    ``export_rate`` always yields a number (an absent rate reads 0), so the
    slot carries this word beside it: a thin sun hour may take grid power
    outside the cheap level only against a KNOWN export price.

    ``level_peak_at(t)`` (#1411) — is the tariff at a peak level then?
    Carried on every slot as ``import_peak``; ``None`` = never. The thin-sun
    rule reads it on a sun slot, the plan's peak hold on every slot (#1566).

    ``co2_at`` (#1085 Part A) — grid CO2 intensity (kg/kWh) at the slot
    start, or ``None`` when no CO2 source is configured. Carried on every
    slot the same way ``price_at`` is; a raising accessor degrades to an
    honestly-unknown CO2 figure rather than costing the slot.

    ``edges`` (#1456) — where the price changes off the grid
    (``tariff_edges``, sorted). A slot ends there, so a calendar's 06:30
    change is not priced as the 06:00 hour.
    """
    rate_at = export_rate_fn(export_rate)

    def _peak(ts: datetime) -> bool:
        if level_peak_at is None:
            return False
        try:
            return bool(level_peak_at(ts))
        except Exception:  # noqa: BLE001 — no level is not a peak
            return False

    slots = []
    t = start
    while t < end:
        # Ends align to the market grid: an odd start (a mid-interval
        # re-plan — the 00:01 midnight-pause finding, 09.08) yields a
        # PARTIAL first slot to the next boundary, then full steps — so
        # an interrupted run can continue NOW instead of pausing to the
        # next full hour.
        slot_end = next_slot_end(t, end, step_s, edges)
        hours = (slot_end - t).total_seconds() / 3600.0
        if hours <= 0:
            break
        solar_w = (expected_solar_kwh_between(
            t, slot_end, day_kwh=day_kwh, sunrise=sunrise, sunset=sunset)
            * 1000.0 / hours)
        try:
            home_w = max(0.0, float(home_w_at(t)))  # type: ignore[arg-type]  # a None raises and is caught below
        except Exception:  # noqa: BLE001 — a broken profile is a flat 0
            home_w = 0.0
        surplus_w = solar_w - home_w
        co2 = None
        if co2_at is not None:
            try:
                c = co2_at(t)
                co2 = float(c) if c is not None else None
            except Exception:  # noqa: BLE001 — no reading, honestly
                co2 = None
        # (#1310) Asked for every slot: a surplus slot is cheap for the
        # packer, but the tariff may still be at its peak.
        try:
            level_cheap = bool(level_cheap_at(t))
        except Exception:  # noqa: BLE001 — no level is not cheap
            level_cheap = False
        if rate_cheap_at is None:
            tariff_cheap = level_cheap
        else:
            try:
                tariff_cheap = bool(rate_cheap_at(t))
            except Exception:  # noqa: BLE001 — no level is not cheap
                tariff_cheap = False
        if surplus_w >= surplus_margin_w:
            # (#1383) what a grid kWh costs here, for a load too big for
            # the surplus; the slot's ``price`` stays the export rate
            try:
                p_in = price_at(t)
                import_price = float(p_in) if p_in is not None else None
            except Exception:  # noqa: BLE001 — unknown, the surplus only
                import_price = None
            slots.append(LedgerSlot(
                start=t, end=slot_end,
                # (#871) NOT max(0.0, …). The clamp made a negative export rate
                # — one you PAY — look identical to a free kWh, and a planner
                # cannot prefer another sink over a cost it cannot see. ``or 0.0``
                # still handles an absent rate, the only case the clamp covered.
                price=rate_at(t),
                level_cheap=True, tariff_cheap=tariff_cheap, home_w=0.0,
                cap_override_w=surplus_w, import_price=import_price,
                import_cheap=level_cheap,
                export_known=bool(export_known),
                import_peak=_peak(t),
                solar_w=solar_w, home_gross_w=home_w,
                co2=co2, day=True,
            ))
        else:
            price = None
            try:
                p = price_at(t)
                price = float(p) if p is not None else None
            except Exception:  # noqa: BLE001 — unpriced, honestly
                price = None
            slots.append(LedgerSlot(
                start=t, end=slot_end,
                price=price, level_cheap=level_cheap,
                tariff_cheap=tariff_cheap,
                home_w=max(0.0, home_w - solar_w),
                # (#1566) the plan's peak hold asks it here too: without
                # it a dear day hour read "not dear" and the plan kept the
                # pack where SEM lets it cover the house
                import_peak=_peak(t),
                solar_w=solar_w, home_gross_w=home_w,
                co2=co2, day=True,
            ))
        t = slot_end
    return slots


def _merge_windows(slots: list[Any]) -> list[Any]:
    """Adjacent qualifying slots become one window — the card draws bands,
    not slivers."""
    out: list[Any]
    out = []
    for s in sorted(slots, key=lambda s: s.start):
        if out and out[-1]["end"] == s.start.isoformat():
            out[-1]["end"] = s.end.isoformat()
        else:
            out.append({"start": s.start.isoformat(),
                        "end": s.end.isoformat()})
    return out


def tomorrow_preview(*, day_start: datetime, day_end: datetime, day_kwh: float, sunrise: datetime, sunset: datetime,
                     home_w_at: Callable[[datetime], float | None], price_at: Callable[[Any], float | None], level_cheap_at: Callable[[datetime | None], bool], stamps_at: datetime,
                     export_rate: Any = 0.0, rate_cheap_at: Callable[[Any], bool] | None = None, edges: Sequence[Any] = ()) -> dict[str, Any]:
    """(#638 consolidation / #722) The NEXT energy day's books, previewed.

    tintinz's Today|Tomorrow idea (#722), adopted onto the one data path:
    the preview is built by the SAME slot machinery and the SAME tariff
    accessors as the plan itself, anchored to the target day — which is
    what makes it time-invariant (the #722 review's open MEDIUM was a
    tomorrow view composed from today-anchored values, whose rows
    changed with the hour you looked at it).

    ``prices``: ``final`` when the provider prices tomorrow midday,
    ``preliminary`` while the day-ahead is unpublished — a static/ToU
    schedule is always known, so it always reads final. No demands, no
    verdicts: the plan for that day honestly does not exist until it
    stamps at ``stamps_at``.
    """
    slots = build_day_slots(   # NO-PEAK-WALK: windows only, no pack walked
        start=day_start, end=day_end, day_kwh=day_kwh,
        sunrise=sunrise, sunset=sunset, home_w_at=home_w_at,
        price_at=price_at, level_cheap_at=level_cheap_at,
        rate_cheap_at=rate_cheap_at,
        # (#924) This surface reads WINDOWS, never a price — but a builder
        # that takes the rate and is not given it is how #755 was undone
        # on a sibling path. Carry it, so a future reader is right by
        # construction rather than by luck.
        export_rate=export_rate,
        edges=edges,     # (#1456) a tariff change inside an hour
    )
    probe = day_start + (day_end - day_start) / 2
    try:
        p = price_at(probe)
    except Exception:  # noqa: BLE001 — unpriced, honestly
        p = None
    return {
        "forecast_kwh": round(float(day_kwh), 1),
        "prices": "final" if p is not None else "preliminary",
        "surplus_windows": _merge_windows(
            [s for s in slots if s.cap_override_w is not None]),
        # (#1310) The tariff's word: a sunny cheap hour is still cheap, and
        # a sunny peak hour is not.
        "cheap_windows": _merge_windows(
            [s for s in slots if s.tariff_cheap]),
        "night_open": day_end.isoformat(),
        "stamps_at": stamps_at.isoformat(),
    }


def tariff_price_at(prov: Any, ts: datetime) -> float | None:
    """The ONE price accessor every planner surface reads (#638) — night
    slots, day slots, the tomorrow preview. None = honestly unpriced.
    Pure duck-typing over the provider so fakes and all three provider
    kinds answer alike; a second copy of this logic is how a parallel
    price path starts — add consumers, not copies."""
    if hasattr(prov, "get_price_at"):
        try:
            p = prov.get_price_at(ts)
            return float(p) if p is not None else None
        except Exception:  # noqa: BLE001 — unpriced, honestly
            return None
    return None


#: (#1390) A calendar's windows start on the quarter hour.
RATE_RUN_STEP = timedelta(minutes=15)


def rate_runs(prov: Any, start: datetime, end: datetime, step: timedelta = RATE_RUN_STEP) -> list[Any]:
    """(#1390) The tariff's own prices from ``start`` to ``end``, as runs
    ``[{"start", "end", "price"}]`` in the shape of the plan's slots.

    For a tariff whose prices are a rule (a schedule, two rates): the plan
    card draws its price lane from them where the plan's slots end, so
    tomorrow's peak is not drawn as one price. Read through
    ``tariff_price_at`` (the plan's own accessor) once per ``step``,
    stepped in UTC so a clock change neither skips nor repeats an hour. A
    step with no known price is left out. ``start`` must be tz-aware; the
    runs are written in its time zone.
    """
    tz = start.tzinfo
    t = start.astimezone(timezone.utc)
    stop = end.astimezone(timezone.utc)
    runs: list[Any] = []
    while t < stop:
        e = min(t + step, stop)
        p = tariff_price_at(prov, t.astimezone(tz))
        if p is not None and math.isfinite(p):
            # not rounded: the same number as the plan's slot for this hour
            last = runs[-1] if runs else None
            if last is not None and last["_e"] == t and last["price"] == p:
                last["_e"] = e
            else:
                runs.append({"_s": t, "_e": e, "price": p})
        t = e
    return [{"start": r["_s"].astimezone(tz).isoformat(),
             "end": r["_e"].astimezone(tz).isoformat(),
             "price": r["price"]} for r in runs]


def tariff_export_rate_at(prov: Any, ts: datetime, fallback: float) -> float:
    """The ONE feed-in price accessor every planner surface reads (#1162) —
    what a kWh exported at ``ts`` earns, from the same provider the live
    export rate comes from. ``fallback`` (the configured rate) answers for a
    provider that cannot say, so a static install prices exactly as before."""
    if hasattr(prov, "get_export_rate_at"):
        try:
            p = prov.get_export_rate_at(ts)
            if p is not None:
                return float(p)
        except Exception:  # noqa: BLE001 — the configured rate, honestly
            pass
    return float(fallback or 0.0)


def export_rate_fn(rate: float) -> Any:
    """(#1162) A builder's ``export_rate`` as a function of the slot start:
    a callable passes through, a number is that rate all day."""
    if callable(rate):
        def _at(ts: datetime) -> float:
            try:
                return float(rate(ts) or 0.0)
            except Exception:  # noqa: BLE001 — an unread rate earns nothing
                return 0.0
        return _at
    # (#871) NOT max(0.0, …): a negative rate is one you PAY and must stay
    # visible; ``or 0.0`` only covers an absent rate.
    flat = float(rate or 0.0)
    return lambda ts: flat


def tariff_cheap_at(prov: Any, ts: datetime) -> bool:
    """The ONE cheap-level accessor (#638) — the same gate execution's
    cheap-hours loads fire on. (#1372) A thin wrapper: ``PriceView`` with
    the plan rule (the raw level; an unknown level is never cheap, #994)."""
    return PriceView(prov).cheap_at(ts)


def tariff_rate_cheap_at(prov: Any, ts: datetime) -> bool:
    """(#1310) Is this hour at the tariff's cheap rate? What the plan card's
    band, the tomorrow preview and Assist show. Execution's gates read
    ``tariff_cheap_at``, which also refuses a day that holds one rate
    (#994). A provider without the rate word answers with the gate's.
    (#1372) Asked through ``PriceView``; same answers."""
    return PriceView(prov).rate_cheap_at(ts)


def rate_cheap_fn(prov: Any) -> Callable[[Any], bool] | None:
    """(#1310) A builder's ``rate_cheap_at`` for ``prov``, or ``None`` when
    the tariff's rate word is its price level (a dynamic tariff): the slot
    then reuses the gate's answer instead of asking the same level twice,
    ~400 times on a 15-min curve. (#1372) Asked through ``PriceView``."""
    if PriceView(prov).rate_cheap_fn() is None:
        return None
    # PRICE-ASK: this file's own thin wrapper over the price view
    return lambda ts: tariff_rate_cheap_at(prov, ts)


def provisional_soc_curve(ledger: list[Any], *, capacity_kwh: float,
                          max_charge_w: float) -> list[Any]:
    """(08-08: "we can also predict the battery level") — the
    battery's likely path through a walked day ledger.

    The trajectory walk models the DISCHARGE side (home draws battery to
    the floor); through a surplus day the leftover sun CHARGES it. The
    curve is the walk's per-slot soc plus cumulative leftover-surplus
    charging — leftover meaning the slot's surplus budget minus what the
    pack already granted to devices (``grid_committed_w``) — bounded by
    the charge power cap and the pack's capacity. An approximation by
    design (charging feeds back into later coverage only via the base
    walk), published under a preview that says *provisional* out loud.
    """
    if capacity_kwh <= 0 or not ledger:
        return []
    pts = []
    charged = 0.0
    for s in ledger:
        soc = min(capacity_kwh, s.soc_kwh + charged)
        pts.append({"t": s.start.isoformat(), "kwh": round(soc, 2)})
        leftover_w = 0.0
        if s.cap_override_w is not None:
            leftover_w = max(0.0, s.cap_override_w - s.grid_committed_w)
        room = max(0.0, capacity_kwh - soc)
        charged += min(min(leftover_w, max_charge_w) * s.hours / 1000.0,
                       room)
    last = ledger[-1]
    end = min(capacity_kwh,
              max(0.0, last.soc_kwh - last.home_batt_kwh) + charged)
    pts.append({"t": last.end.isoformat(), "kwh": round(end, 2)})
    return pts


def market_step_s(prov: Any, default_s: int = 3600) -> int:
    """The tariff's own market granularity, from its published curve.

    (Rien's shape, 08-08) A 15-minute market planned with hourly slots
    holds but goes blind: each slot wears its first quarter's price and
    sub-hour cheap windows vanish. The step is derived from the spacing
    of the provider's ``upcoming_prices`` timestamps — 900 s where the
    market is 15-min, the hourly default where there is no curve to ask
    (static tariffs). Bounded to [300 s, 1 h]: anything outside is a
    malformed curve, not a market.
    """
    try:
        ups = getattr(prov.get_tariff_data(), "upcoming_prices", None) or []
        ts = [p.timestamp for p in ups[:8]
              if getattr(p, "timestamp", None) is not None]
        deltas = sorted({int((b - a).total_seconds())
                         for a, b in zip(ts, ts[1:], strict=False)
                         if (b - a).total_seconds() > 0})
        if deltas and 300 <= deltas[0] <= 3600:
            return deltas[0]
    except Exception:  # noqa: BLE001 — no curve is the hourly default
        pass
    return default_s


def align_to_step(t: datetime, step_s: int) -> Any:
    """Floor ``t`` onto the market grid (anchored at the hour)."""
    into = t.minute * 60 + t.second
    floored = (into // step_s) * step_s if step_s < 3600 else 0
    return t.replace(minute=0, second=0, microsecond=0) + timedelta(
        seconds=floored)


def tariff_edges(providers: Any, start: datetime, end: datetime | None) -> list[Any]:
    """(#1456) Where a price changes inside ``(start, end)``, sorted.

    The slot grid is the market step from the hour (``market_step_s``).
    A calendar or Schedule-helper tariff has no curve, so its step is an
    hour, and a change at 06:30 sat inside the 06:00 slot, which took the
    cheap price for the whole hour. Each provider names its own changes
    (``price_changes``). ``providers`` is one provider or several: the
    house tariff and a device's own tariff (#1417) both price slots.
    A provider that cannot say adds none.

    Each change is given in ``start``'s time zone. A slot ends at a change
    and the next slot starts there, and a calendar reads the hour in the
    moment's own zone: a UTC change from a price list made every later
    slot read its rules in UTC (review).
    """
    if providers is None:
        return []
    if not isinstance(providers, (list, tuple, set)):
        providers = [providers]
    tz = getattr(start, "tzinfo", None)
    out = set()
    for prov in providers:
        fn = getattr(prov, "price_changes", None)
        if not callable(fn):
            continue
        try:
            for t in fn(start, end) or ():
                if isinstance(t, datetime) and start < t < end:  # type: ignore[operator]  # a None raises and is caught below
                    out.add(t.astimezone(tz) if tz is not None else t)
        except Exception:  # noqa: BLE001 — no change known, the grid only
            continue
    return sorted(out)


def next_slot_end(t: datetime, end: datetime, step_s: int, edges: Sequence[Any] = ()) -> Any:
    """(#1456) The ONE rule for where a slot that starts at ``t`` ends.

    The next market boundary (``align_to_step``; an odd ``t`` gives a
    partial slot to it), never past ``end``, and never past a price change
    in ``edges`` (sorted, ``tariff_edges``). A slot is priced by its start,
    so a change inside it is a price nobody sees.
    """
    stop = align_to_step(t + timedelta(seconds=step_s), step_s)
    if stop <= t:
        stop = t + timedelta(seconds=step_s)
    stop = min(stop, end)
    i = bisect_right(edges, t)
    if i < len(edges) and edges[i] < stop:
        return edges[i]
    return stop
