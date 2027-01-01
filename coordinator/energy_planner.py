"""#638 — the Night Ledger and the joint energy packer.

One shared, pure structure over EXISTING knowledge (spec:
docs/superpowers/specs/2026-07-28-overnight-flow-plan-design.md): an
hour-by-hour (or 15-min — slots follow the market) table of the night —
price, expected home draw (weekday-aware), the battery SOC trajectory, and
the grid headroom that shrinks THE HOUR the battery empties and home lands
on the meter (the takeover). The four kinds of floors pack into the ledger
by the one priority list (#576); the output is a report + the same signal
shapes the reactive system already consumes.

Disciplines (unchanged): greedy, deterministic, explainable — no optimizer.
Floors move WHEN and HOW FAST, never WHETHER; what cannot fit is REPORTED.
Pure: no clock reads, no I/O, no Home Assistant imports.

Tariff robustness (spec §tariff): slots may be UNPRICED (day-ahead not yet
published) — price-driven demands pack only into priced slots and the
price-fingerprint replan re-derives the ledger when the series lands;
cheap-hours loads pack only into slots the provider's LEVEL marks cheap,
because that is what execution's ``price_is_cheap`` gate fires on.
"""
from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from typing import Any, Optional, cast
from collections.abc import Callable, Collection

from .charge_end import top_pct_or_full
from .dear_hold import sun_fits_pack
from .price_view import day_has_cheaper, price_no_dearer
from .thin_sun import (blended_price, pack_out_of_the_way, thin_sun_pays,
                       waiting_gains_nothing)

FIT_EPS = 0.999          # "fits" = this share of the need; the plan wait accepts the same (#1289)
_W_EPS = 1.0              # grants below 1 W are noise

#: (#1321) Why the packer put a block where it did — one code per branch of
#: ``pack_night`` that places energy. The card turns each into words
#: (``next_reason_<code>``).
#:   top_up_late     — the late part, charged right before the deadline
#:   one_block       — the cheapest run of back-to-back hours (contiguous)
#:   solar           — a sun slot: the surplus runs it
#:   cheap_hours     — a cheap-level hour, the only kind this load may use
#:   cheapest_hours  — among the cheapest priced hours
#:   before_deadline — the cheapest hours that still end by the deadline;
#:                     a cheaper hour lies after it
#:   no_price_yet    — an hour with no price published (Keep-at goals)
#:   from_battery    — drawn from the home battery, not the grid
#:   sun_plus_grid   — a thin sun hour, the rest from the grid (#1383)
#:   no_cheaper_hour — no dearer hour was open to the load: the block sits
#:                     there because nothing else is left, not by price (#1388)
REASON_CODES = ("top_up_late", "one_block", "solar", "cheap_hours",
                "cheapest_hours", "before_deadline", "no_price_yet",
                "from_battery", "sun_plus_grid", "no_cheaper_hour")


# ---------------------------------------------------------------------------
# Inputs
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Demand:
    """One 'must-have by morning'.

    ``source`` fixes where the energy comes from (config decides, not the
    packer): 'grid' consumes headroom and pays the curve (EV floors — the
    never-from-battery rule — cheap-hours loads, battery pre-charge);
    'battery' spends the trajectory above the sunrise floor (Tier-2 loads).

    ``min_power_w``: EV min-amps floor; binary loads: == max (rated);
    battery: 0. ``needs_cheap_level``: execution gates this demand on the
    provider's price LEVEL (cheap-hours loads) — the packer must match.
    ``min_run_s``/``min_gap_s``: the #688 anti-cycle windows — an allocation
    shorter than min-run would physically run min-run anyway, so the plan
    quantizes honestly. ``priority``: one-list position, LOWER packs first
    (callers negate the drag-list number). ``contiguous`` (#1023): the need
    is met in ONE run of back-to-back slots — the cheapest such run — or,
    when no run can hold it, slot-wise with a note saying so. ``late_s``
    (#1023): the last ``late_s`` seconds before the deadline are charged
    first, price-blind, at the headroom there, ending AT the deadline; the
    rest is packed to end before that window opens.
    """
    id: str
    kind: str                       # 'ev' | 'load' | 'battery'
    energy_kwh: float
    max_power_w: float
    min_power_w: float = 0.0
    deadline: Optional[datetime] = None
    priority: int = 0
    source: str = "grid"            # 'grid' | 'battery'
    needs_cheap_level: bool = False
    min_run_s: int = 0
    min_gap_s: int = 0
    contiguous: bool = False
    late_s: int = 0
    #: (#1330) A load's grid finish waits while the sun may still finish it
    #: (#953): a priced slot is used only from this time on, a slot that holds
    #: it from this time. A sun slot stays open, the sun runs the load there.
    #: None = no wait, exactly as before.
    sun_waits_until: Optional[datetime] = None
    #: (#812) The device's own tariff (``device_tariff.PlanTariff``): its
    #: price and cheap level per slot, read in place of the house's. None =
    #: the house tariff, exactly as before.
    tariff: Any = field(default=None, compare=False)
    #: (#1102) A Keep-at goal is a promise, not opportunism: with no price
    #: published it may still use unpriced slots — after every priced one,
    #: sun slots first, then the hours closest to its deadline. Its cost is
    #: then unknown (None), never 0.
    unpriced_ok: bool = False
    #: (#1369) A Keep at goal on a day with ONE price (a weekend on a
    #: two-rate tariff, a flat tariff): no hour is cheaper than another, so
    #: the goal is met in a night hour without sun instead of not at all.
    one_price_ok: bool = False
    #: (#1081) Of ``energy_kwh``, the part above a goal's Keep at (a pre-heat
    #: top): bought only in a CHEAP hour, never through ``one_price_ok``.
    #: 0 = the whole ask is the goal, exactly as before.
    cheap_only_kwh: float = 0.0
    #: (#1081) A heat pump with a COP curve: ``cop_at(slot start)`` → the
    #: COP at that hour. Its grid slots are RANKED by price ÷ COP (the price
    #: of heat); the kWh asked and the cost reported stay electricity. None
    #: = ranked by price, exactly as before.
    cop_at: Any = field(default=None, compare=False)
    #: (#1383) In a sun slot the surplus is thinner than this demand's minimum
    #: power: it may take the rest from the grid, at the slot's import price,
    #: within the grid limit. False = the sun slot offers the surplus only,
    #: exactly as before.
    grid_in_sun: bool = False
    #: (#1388) A battery charge: the room the pack has up to the scheduler's
    #: target at the stamp (kWh). The packer asks the room at the CHARGE slot
    #: in its own walked path — a night that drains the pack opens more room
    #: later — so the ask never exceeds what the pack can take there. None =
    #: no cap, exactly as before.
    room_kwh: Optional[float] = None
    #: (#1362) A grid slot priced at or above this is closed to the demand.
    #: A battery charge carries the scheduler's break-even here: a kWh
    #: bought there costs more than it saves. Sun slots stay open (the
    #: surplus is not bought). None = no limit, exactly as before.
    max_price: Optional[float] = None
    #: (#1469) A Sun + tariff car (battery help on or off): a dark DAY hour
    #: is open to it only while waiting gains nothing (``_day_grid_ok``).
    #: False = exactly as before.
    no_cheaper_day: bool = False


@dataclass
class LedgerSlot:
    """One market slot of the night. ``price=None`` = unpriced (not yet
    published). The trajectory fields are computed by ``build_night_ledger``
    and re-derived as packing mutates the battery's path."""
    start: datetime
    end: datetime
    price: Optional[float]
    # May a cheap-only demand run here? True on a cheap tariff hour AND on
    # a sun-surplus day hour (the sun is free), so it is the PACKER's word.
    level_cheap: bool = False
    # (#1310) The tariff's own word for this hour, sun or not. The card's
    # cheap band and Assist read this one: a sunny peak hour painted as
    # "cheap hours" made a peak tariff look cheap (class 47).
    tariff_cheap: bool = False
    home_w: float = 0.0
    # (#1085 Part A) grid CO2 intensity, kg/kWh; None = no reading/forecast
    # for this slot. Carried, never derived from price — the two signals
    # can disagree (a cheap hour on a fossil-heavy mix).
    co2: Optional[float] = None
    # (#755) the world this slot was built from. A day slot derived its
    # surplus from solar minus house and then threw both away, so nothing
    # downstream could say how much solar a slot carried — which made a
    # predicted self-consumption share impossible to compute. ``home_w``
    # keeps its old meaning (the NET draw that rides the ledger walk; zero
    # on a surplus slot, where the house runs on the same sun).
    solar_w: float = 0.0
    home_gross_w: float = 0.0
    # computed by the walk:
    soc_kwh: float = 0.0            # battery energy at slot START
    home_grid_w: float = 0.0        # home's share on the METER this slot
    home_batt_kwh: float = 0.0      # home energy the battery actually covered
    headroom_w: float = float("inf")
    # packing events, applied/preserved on every walk:
    batt_out_kwh: float = 0.0       # Tier-2 loads drawing the battery
    batt_out_w: float = 0.0         # their CONCURRENT power (all start at
                                    # slot start — the discharge limit is an
                                    # instantaneous bottleneck, not an average)
    batt_in_kwh: float = 0.0        # pre-charge raising the trajectory (G4 hook)
    cap_kwh: float = 0.0            # (#1377) pack capacity; 0 = unknown, no cap
    # (#1601) the level, in % of cap_kwh, up to which the pack takes sun
    sun_top_pct: float = 100.0
    grid_committed_w: float = 0.0   # grid power already allocated here — a
                                    # re-walk must NOT resurrect spent headroom
    # explicit per-slot cap override (compat path); None = derive from peak
    cap_override_w: Optional[float] = None
    # (#1383) What a kWh from the grid costs in a sun slot (``price`` holds the
    # export rate there). None = unknown: the slot offers the surplus only.
    import_price: Optional[float] = None
    # (#1383) Is the TARIFF at a cheap level this hour (execution's word)?
    # The live gate tops the car up from the grid by day then, so the plan
    # assists a thin sun slot then.
    import_cheap: bool = False
    # (#1411) Did the user give SEM an export price? ``price`` on a sun slot
    # always holds a number (an absent rate reads 0); only a KNOWN one may
    # start a grid charge in a thin sun hour outside the cheap level
    # (``thin_sun.thin_sun_pays``). False = exactly as before.
    export_known: bool = False
    # (#1411) Is the tariff at a PEAK level this hour? The live gate pauses
    # every grid top-up of the car then, so no thin sun slot takes grid
    # power there. (#1460, #1566) The plan's peak hold lets go of the pack
    # in such an hour, as live does: every slot builder sets it.
    import_peak: bool = False
    # (#1362) SEM keeps the pack this slot (the house sink in a cheap hour,
    # ``sink_verdicts.house_keeps_pack``): the house buys from the grid and
    # the pack gives it only what the meter may not buy. A battery-run load
    # is booked as before (left open). Set by ``build_night_ledger``;
    # False = exactly as before.
    pack_kept: bool = False
    # (#1362) set on a slot that waits for the next dear hour: the sun in
    # kWh the pack must have room for. The walk keeps the slot while it fits.
    dear_sun_kwh: Optional[float] = None
    # (#1469) A DAY hour (``build_day_slots``: now → tonight's window). A
    # car in Sun + tariff (``Demand.grid_in_sun``) may take a dark day hour
    # from the grid only while waiting gains nothing
    # (``thin_sun.waiting_gains_nothing``) — the live gate asks the same.
    # False = a night hour, exactly as before.
    day: bool = False

    @property
    def hours(self) -> float:
        return max(0.0, (self.end - self.start).total_seconds() / 3600.0)


# ---------------------------------------------------------------------------
# The ledger
# ---------------------------------------------------------------------------

def build_night_ledger(slots: list[Any], *, soc_kwh: float, floor_kwh: float, max_discharge_w: float,
                       peak_limit_w: float, capacity_kwh: float = 0.0,
                       house_sink_enabled: bool = False, peak_hold: dict[str, Any] | None = None,
                       keep_for_dear: float | None = None,
                       save_for_dear: Any = None,
                       sun_top_pct: float = 100.0) -> list[Any]:
    """Walk the night once: home draws the battery down to the sunrise floor
    (bounded by discharge power), the remainder lands on the meter, and the
    grid headroom per slot follows. ``_walk`` re-runs whenever packing
    changes the battery's path — a Tier-2 draw empties it EARLIER, the
    takeover hour moves, and later grid headroom shrinks.

    (#1362) ``house_sink_enabled``: the user's "keep the battery in cheap
    hours" switch. Each slot asks the live rule (``house_keeps_pack``) with
    its own cheap word — execution's: ``import_cheap`` on a sun slot, whose
    ``level_cheap`` is the packer's, else ``level_cheap``.

    (#1362) ``keep_for_dear``: the sun in kWh the pack must have room for
    before the next dear hour (``DearHold.night_sun_kwh``, the cycle's own
    fact); ``None``: nobody can say, nothing more is kept. A slot at the
    tariff's cheap RATE that its own day does not call cheap (a weekend
    under a two-rate tariff) is then kept as the live rule keeps it
    (``keeps_for_dear_hour``): while that sun fits into the pack at the
    level the walk reached (``sun_fits_pack``). A pack too full feeds the
    house until it has the room, then waits.

    (#1601) ``sun_top_pct``: the level, in % of ``capacity_kwh``, up to
    which the packs take sun (``coordinator._sun_top_of``, the value the
    live hold reads). The room for that sun counts up to it, not to 100 %.

    (#1506) ``save_for_dear``: the cycle's ``SaveForDear`` when the house
    sink saves a pack that is too small for the dearest hours, else
    ``None``. Each slot asks the live rule (``SaveForDear.saves``) with its
    own grid price and start: a saved slot keeps the pack like a cheap one.

    (#970, #1460) ``peak_hold``: the live peak hold's inputs (``target_w``,
    ``pack_soc``, ``release_soc``, ``sun_refills_pack``, ``released``) when
    "keep the battery for the peak limit" is on, else ``None``. Each slot
    asks the live rule (``peak_hold_keeps``) with its own dear word
    (``import_peak``): a held slot keeps the pack like the house sink."""
    from .sink_verdicts import (house_keeps_pack, keeps_for_dear_hour,
                                peak_hold_keeps)
    top_pct = top_pct_or_full(sun_top_pct)
    ledger = sorted(slots, key=lambda s: s.start)
    for s in ledger:
        s.cap_kwh = float(capacity_kwh or 0.0)
        s.sun_top_pct = top_pct
        cheap = (s.import_cheap if s.cap_override_w is not None
                 else s.level_cheap)
        s.pack_kept = house_keeps_pack(house_sink_enabled, cheap) or bool(
            peak_hold and peak_hold_keeps(
                dear=bool(getattr(s, "import_peak", False)), **peak_hold))
        # (#1506) …or saved for a dearer hour. A sun slot's ``price`` is
        # the export rate; its grid price is ``import_price``.
        # Not beside the peak hold: live, that hold answers first.
        if save_for_dear is not None and not s.pack_kept and not peak_hold:
            s.pack_kept = bool(save_for_dear.saves(
                s.import_price if s.cap_override_w is not None else s.price,
                s.start))
        # (#1362) a slot that waits for the dear hour while the sun fits:
        # the walk asks it with the level it reached
        s.dear_sun_kwh = (
            float(keep_for_dear) if keep_for_dear is not None
            and not s.pack_kept
            and house_keeps_pack(house_sink_enabled, keeps_for_dear_hour(
                getattr(s, "tariff_cheap", False), cheap, True))
            else None)
    _walk(ledger, soc_kwh, floor_kwh, max_discharge_w, peak_limit_w)
    return ledger


def _house_ask_kwh(s: Any, home_kwh: float, peak_limit_w: float) -> float:
    """(#1362) What the house asks of the pack this slot. A kept slot asks
    only what the meter may not buy over the peak limit (the live #1003
    cover under the hold); with no limit, nothing."""
    if not getattr(s, "pack_kept", False):
        return home_kwh
    if not peak_limit_w or peak_limit_w <= 0:
        return 0.0
    return max(0.0, home_kwh - float(peak_limit_w) * s.hours / 1000.0)


def level_after_charge(s: Any, soc: float | None = None) -> float:
    """(#1377) Pack level once this slot's planned charge has arrived,
    held at the pack's capacity: the one place the trajectory is capped."""
    lvl = (float(s.soc_kwh) if soc is None else float(soc)) + float(
        getattr(s, "batt_in_kwh", 0.0) or 0.0)
    cap = float(getattr(s, "cap_kwh", 0.0) or 0.0)
    return min(lvl, cap) if cap > 0 else lvl


def _walk(ledger: list[Any], soc_kwh: float, floor_kwh: float, max_discharge_w: float, peak_limit_w: float) -> None:
    soc = float(soc_kwh)
    for s in ledger:
        s.soc_kwh = soc
        h = s.hours
        # Pre-charge raises the trajectory (energy arrives this slot).
        soc = level_after_charge(s, soc)
        # (#1362) a slot that waits for the next dear hour is kept while
        # the sun before that hour fits into the pack as it stands here
        _sun = getattr(s, "dear_sun_kwh", None)
        if _sun is not None:
            _cap = float(getattr(s, "cap_kwh", 0.0) or 0.0)
            # no capacity, no room to read: not kept, as live. (#1601) The
            # room counts up to where the packs stop, as live counts it.
            _top = _cap * top_pct_or_full(
                getattr(s, "sun_top_pct", 100.0)) / 100.0
            s.pack_kept = _cap > 0 and sun_fits_pack(
                _sun, _top - soc, _cap) is True
        # Home draws battery first — energy above the floor, power-bounded.
        home_kwh = s.home_w * h / 1000.0
        avail = max(0.0, soc - floor_kwh)
        # (#1362) a kept slot: the house buys, the pack covers only the
        # meter's excess over the peak limit
        batt_home = min(_house_ask_kwh(s, home_kwh, peak_limit_w), avail,
                        max_discharge_w * h / 1000.0 if h > 0 else 0.0)
        # Tier-2 loads booked into this slot also draw the battery.
        batt_loads = min(s.batt_out_kwh, max(0.0, avail - batt_home))
        soc -= batt_home + batt_loads
        s.home_batt_kwh = batt_home
        s.home_grid_w = (home_kwh - batt_home) / h * 1000.0 if h > 0 else 0.0
        # Re-walks must PRESERVE grid allocations already packed here
        # (grid_committed_w) — recomputing headroom from peak − home alone
        # would resurrect spent headroom and let a later demand over-
        # subscribe the cap (reviewer HIGH, 2026-07-29).
        if s.cap_override_w is not None:
            s.headroom_w = max(0.0, float(s.cap_override_w)
                               - s.grid_committed_w)
        elif peak_limit_w and peak_limit_w > 0:
            s.headroom_w = max(0.0, peak_limit_w - s.home_grid_w
                               - s.grid_committed_w)
        else:
            s.headroom_w = float("inf")


def battery_at_end(ledger: list[Any], floor_kwh: float, capacity_kwh: float) -> Optional[dict[str, Any]]:
    """(#1321) The battery's expected level when the walked ledger ends:
    ``{"kwh", "pct", "at"}``. The last slot replays the walk's own step
    (charge in, house draw, battery-sourced loads), so the number is the
    trajectory the plan used. None without slots or a battery."""
    if not ledger or not capacity_kwh or capacity_kwh <= 0:
        return None
    s = ledger[-1]
    soc = level_after_charge(s)
    if capacity_kwh and not getattr(s, "cap_kwh", 0.0):
        soc = min(soc, float(capacity_kwh))
    avail = max(0.0, soc - float(floor_kwh))
    batt_home = float(getattr(s, "home_batt_kwh", 0.0) or 0.0)
    batt_loads = min(float(getattr(s, "batt_out_kwh", 0.0) or 0.0),
                     max(0.0, avail - batt_home))
    end = max(0.0, soc - batt_home - batt_loads)
    return {"kwh": round(end, 2),
            "pct": round(min(100.0, end / float(capacity_kwh) * 100.0), 1),
            "at": s.end.isoformat()}


_ONE_RATE_MIN_HOURS = 3.0


def demand_why(allocations: Any, ledger: list[Any], source: str = "grid",
               cop_at: Any = None) -> Optional[dict[str, Any]]:
    """(#1321) One reason code for where a demand's runs landed, for the
    Plan card's "Why this plan" list: ``{"code", "params"}`` or None when
    nothing was placed. Read off what the packer did, never re-decided:

    * ``from_battery`` — a battery-sourced (Tier-2) demand;
    * ``on_sun`` — every run sits in a sun slot;
    * ``before_departure`` — a run is the late top-up before the deadline;
    * ``unpriced_hours`` — a run had no published price;
    * ``short_window`` — too little of the night is left to choose hours by
      price (the ledger spans under ``_ONE_RATE_MIN_HOURS``);
    * ``one_rate`` — the night has one price, so the hours are not chosen
      by price;
    * ``cheapest_hours`` — otherwise: the cheapest priced hours, with the
      average price (``price``) of the runs;
    * ``cheapest_heat`` — a heat pump with a COP curve (#1081): its hours
      were ranked by the price of heat; ``cop`` is the mean COP of its runs.
    """
    runs = [a for a in allocations]
    if not runs:
        return None
    first = min(a.start for a in runs)
    last = max(a.end for a in runs)
    span = {"from": first.isoformat(), "to": last.isoformat()}
    if source == "battery":
        return {"code": "from_battery", "params": span}

    def _slot(a: Any) -> Any | None:
        for s in ledger:
            if s.start <= a.start < s.end:
                return s
        return None

    slots = [_slot(a) for a in runs]
    if all(s is not None and s.cap_override_w is not None for s in slots):
        return {"code": "on_sun", "params": span}
    if any(getattr(a, "late", False) for a in runs):
        return {"code": "before_departure", "params": span}
    if any(a.price is None for a in runs):
        return {"code": "unpriced_hours", "params": span}
    prices = {round(float(s.price), 4) for s in ledger if s.price is not None}
    if len(prices) <= 1:
        # (#1321) a window of an hour or two has one price whatever the tariff
        # is: "one rate all night" would be false when the prices vary later
        hours = sum(getattr(s, "hours", 0.0) or 0.0 for s in ledger)
        if hours < _ONE_RATE_MIN_HOURS:
            return {"code": "short_window", "params": span}
        return {"code": "one_rate", "params": span}
    kwh = sum(a.energy_kwh for a in runs)
    avg = (sum(a.energy_kwh * float(a.price) for a in runs) / kwh) if kwh > 0 else None
    if cop_at is not None and kwh > 0:
        cops = []
        for a in runs:
            try:
                c = cop_at(a.start)
            except Exception:  # noqa: BLE001 — no COP, no heat reason
                c = None
            if isinstance(c, (int, float)) and not isinstance(c, bool) and c > 0:
                cops.append((a.energy_kwh, float(c)))
        if cops:
            cop = sum(k * c for k, c in cops) / sum(k for k, _ in cops)
            return {"code": "cheapest_heat",
                    "params": {**span, "cop": round(cop, 1)}}
    codes = {getattr(a, "code", None) for a in runs}
    if "no_cheaper_hour" in codes and "cheapest_hours" not in codes:
        # (#1388) the blocks' own judgement: nothing was picked by price
        return {"code": "no_cheaper_hour", "params": span}
    return {"code": "cheapest_hours",
            "params": {**span, **({"price": round(avg, 3)} if avg is not None else {})}}


# ---------------------------------------------------------------------------
# Output
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Allocation:
    demand_id: str
    start: datetime
    end: datetime
    power_w: float
    price: Optional[float]
    reason: str
    #: (#1023) the top-up before departure — the card hatches it
    late: bool = False
    #: (#1321) machine reason (one of ``REASON_CODES``) and its numbers
    #: (``price``, ``deadline`` as ISO time) — the card's words for ``reason``
    code: str = ""
    params: Any = field(default=None, compare=False)

    @property
    def energy_kwh(self) -> float:
        return self.power_w / 1000.0 * max(
            0.0, (self.end - self.start).total_seconds() / 3600.0)


@dataclass(frozen=True)
class DemandResult:
    demand_id: str
    status: str                     # 'fits' | 'partial' | 'yields'
    planned_kwh: float
    needed_kwh: float
    est_cost: Optional[float]
    note: str = ""
    # (#1354) The same note as codes + params, for the card to translate:
    # ((code, {param: value}), ...). ``note`` stays for logs.
    note_codes: tuple[Any, ...] = ()


@dataclass(frozen=True)
class EnergyPlan:
    allocations: tuple[Any, ...]
    results: tuple[Any, ...]
    total_cost: Optional[float]
    fits: bool
    takeover: Optional[datetime] = None   # first slot home hits the meter
    #: (#1321) What the same grid energy would cost bought from the first
    #: slot on, at full power — see ``_cost_if_now``. None = unknown.
    cost_if_now: Optional[float] = None

    def summary_lines(self) -> list[Any]:
        """The 22:00 answer, one line per demand."""
        out = []
        for r in self.results:
            if r.status == "fits":
                out.append(f"{r.demand_id}: fits — {r.planned_kwh:.1f} kWh "
                           + (f"planned, est {r.est_cost:.2f}" if r.est_cost is not None
                              else "planned, cost unknown")
                           + (f" ({r.note})" if r.note else ""))
            else:
                gap = r.needed_kwh - r.planned_kwh
                out.append(f"{r.demand_id}: YIELDS {gap:.1f} kWh — "
                           f"{r.planned_kwh:.1f}/{r.needed_kwh:.1f} kWh"
                           + (f" ({r.note})" if r.note else ""))
        return out


# ---------------------------------------------------------------------------
# The packer
# ---------------------------------------------------------------------------

def tariff_slot_price(tariff: Any, slot: Any) -> Any:
    """(#812) A slot's price under a device's own tariff: the tariff's price
    at the slot start, the house price where it has none (or no tariff).
    (#1081) The one rule: the packer prices with it, and the heat cost
    table shows the price the packer used."""
    if tariff is None:
        return slot.price
    own = tariff.price_at(slot.start)
    return slot.price if own is None else own


def pack_night(demands: list[Demand], ledger: list[Any], *, floor_kwh: float = 0.0, max_discharge_w: float = 5000.0,
               peak_limit_w: float = 0.0) -> EnergyPlan:
    """Pack every demand into the ledger, one-list priority first.

    Grid demands take the cheapest PRICED eligible slots within headroom
    (cheap-hours loads additionally require the provider's cheap LEVEL —
    execution's gate). Battery demands (Tier-2) draw the trajectory above
    the sunrise floor, earliest first, price-blind, cost 0 — every draw
    re-walks the trajectory, so a Tier-2 kWh tonight honestly moves the
    takeover hour and shrinks later headroom. Load allocations quantize to
    the anti-cycle window (#688): a run shorter than min-run is planned AT
    min-run (that is what would physically happen), and two blocks of the
    same load never sit closer than min-gap.
    """
    if not ledger:
        results: Any
        results = tuple(
            DemandResult(d.id, "fits" if d.energy_kwh <= 1e-9 else "yields",
                         0.0, round(max(0.0, d.energy_kwh), 3), 0.0,
                         note="no night window",
                         note_codes=(("no_night_window", {}),))
            for d in sorted(demands, key=lambda d: (d.priority, d.id)))
        return EnergyPlan((), results, 0.0,
                             all(r.status == "fits" for r in results), None)

    initial_soc = ledger[0].soc_kwh
    idx = list(range(len(ledger)))
    by_price = sorted(
        (i for i in idx if ledger[i].price is not None),
        key=lambda i: (ledger[i].price, ledger[i].start))
    rank = {i: n + 1 for n, i in enumerate(by_price)}
    unpriced = sum(1 for s in ledger if s.price is None)

    allocations: list[Any]
    allocations = []
    results = []
    late_unpriced = False           # (#1321) a top-up booked an unpriced hour at 0
    last_block_end: dict[str, Any]
    last_block_end = {}             # demand id -> datetime of its last block

    def _price(d: Any, i: int) -> Any:
        """(#812) The slot's price for THIS demand: its own tariff's when
        it has one (unknown there = the house price), else the house's."""
        s = ledger[i]
        if d.tariff is None:
            sun = _sun_grid(d, i)
            return s.price if sun is None else _blend(s, sun[1], d.min_power_w)
        return tariff_slot_price(d.tariff, s)

    def _sun_grid(d: Any, i: int) -> tuple[float | Any, float | Any] | None:
        """(#1383) ``(grant_w, sun_w)`` when sun slot ``i`` is thinner than
        this demand's minimum power and the demand may take the rest from
        the grid, within the grid limit; else None. A load that fits the
        surplus never lands here: it keeps the surplus at the export price."""
        s = ledger[i]
        if (not d.grid_in_sun or d.source == "battery" or d.tariff is not None
                or s.cap_override_w is None or s.import_price is None):
            return None
        sun_w = max(0.0, float(s.cap_override_w) - s.grid_committed_w)
        min_w = max(_W_EPS, float(d.min_power_w))
        if min(float(d.max_power_w), sun_w) >= min_w:
            return None
        # (#1411) Outside the tariff's cheap level the grid's share must PAY:
        # the blended price has to beat the cheapest dark hour still open to
        # this demand, and only with an export price the user gave. The live
        # gate asks ``thin_sun`` the same question (``decide``).
        # A home battery in the ledger: a block only where the walk has the
        # pack FULL. A pack with room takes that sun first — nothing leaves
        # through the meter, so there is no export price to beat. The live
        # gate acts only inside a block of this plan (``ThinSun.in_block``),
        # so where none is booked the charger does not act either.
        if not s.import_cheap and not (
                s.export_known and not s.import_peak
                and pack_out_of_the_way(s.soc_kwh, getattr(s, "cap_kwh", 0.0))
                and thin_sun_pays(
                    sun_w=sun_w, min_w=min_w, export_price=s.price,
                    import_price=s.import_price,
                    cheapest_other=_cheapest_dark(d))):
            return None
        if peak_limit_w and peak_limit_w > 0:
            drawn = max(0.0, s.grid_committed_w - float(s.cap_override_w))
            room = max(0.0, peak_limit_w - s.home_grid_w - drawn)
        else:
            room = float("inf")
        grant = min(float(d.max_power_w), sun_w + room)
        if not s.import_cheap:
            # (#1411) The rule priced the MINIMUM: every watt above it is
            # pure grid at a price that is not cheap, and the live gate
            # charges at the minimum here. More power in fewer hours would
            # also leave the next thin hour's sun to the meter.
            grant = min(grant, min_w)
        return (grant, sun_w) if grant >= min_w else None

    def _cheapest_dark(d: Any) -> Any:
        """(#1411) The cheapest priced hour WITHOUT spare sun that this
        demand may still use — what the grid would cost it otherwise. None
        when no such hour is priced: nothing to beat, so no thin-sun buy."""
        if d.id not in _dark_ref_memo:
            ps = [ledger[j].price for j in idx
                  if ledger[j].cap_override_w is None
                  and ledger[j].price is not None and _in_time(d, j)]
            _dark_ref_memo[d.id] = min(ps) if ps else None
        return _dark_ref_memo[d.id]

    def _blend(s: Any, sun_w: float, power_w: float) -> Any:
        """(#1383) The price of ``power_w`` in a sun slot: the part the sun
        covers at the export rate, the rest at the import price."""
        if power_w <= 0:
            return s.price
        export = 0.0 if s.price is None else float(s.price)
        return blended_price(sun_w, power_w, export, s.import_price)

    def _grant(d: Demand, i: int) -> Any:
        """What grid demand ``d`` may draw in slot ``i``: the headroom, or
        in a thin sun slot the surplus plus the grid's share (#1383)."""
        base = min(float(d.max_power_w), ledger[i].headroom_w)
        if base >= max(_W_EPS, float(d.min_power_w)):
            return base
        sun = _sun_grid(d, i)
        return base if sun is None else sun[0]

    def _slot_price(d: Demand, i: int, power: float) -> Any:
        """The price of ``power`` W of ``d`` in slot ``i`` (a thin sun slot
        blends, #1383); at the slot's own price otherwise."""
        sun = _sun_grid(d, i)
        p = _price(d, i)
        if sun is None or p is None:
            return p
        return _blend(ledger[i], sun[1], power)

    _one_price_memo: dict[str, Any] = {}
    _cheap_ref_memo: dict[str, Any] = {}
    _dark_ref_memo: dict[str, Any] = {}

    def _cheap(d: Any, i: int) -> Any:
        """(#812) Is the slot cheap for THIS demand — the live gate's rule."""
        s = ledger[i]
        return s.level_cheap if d.tariff is None else bool(d.tariff.cheap_at(s.start))

    def _rank_price(d: Demand, i: int) -> Any:
        """(#1081) What orders this demand's slots: the slot's price, or —
        for a heat pump with a COP curve — the price of heat, price ÷ COP
        at that hour. Rank only; the cost stays ``_price``."""
        p = _price(d, i)
        if p is None or d.cop_at is None:
            return p
        try:
            cop = d.cop_at(ledger[i].start)
        except Exception:  # noqa: BLE001 — an unreadable COP ranks by price
            return p
        if not isinstance(cop, (int, float)) or isinstance(cop, bool) or cop <= 0:
            return p
        return float(p) / float(cop)

    def _order(d: Demand) -> list[int]:
        """Grid demands walk the cheapest slots first — by their own price
        (by the price of heat for a heat pump with a COP curve)."""
        if (d.tariff is None and d.cop_at is None
                and not (d.grid_in_sun and any(_sun_grid(d, j) for j in idx))):
            priced = list(by_price)
        else:
            priced = sorted((i for i in idx if _price(d, i) is not None),
                            key=lambda i: (_rank_price(d, i), ledger[i].start))
        if not d.unpriced_ok:
            return priced
        # (#1102) then the unpriced slots: sun first, else nearest the deadline
        rest = [i for i in idx if _price(d, i) is None]
        rest.sort(key=lambda i: (getattr(ledger[i], "cap_override_w", None) is None,
                                 -ledger[i].start.timestamp()))
        return priced + rest

    def _begin(d: Any, i: int) -> Any:
        """(#1330) Where a run of ``d`` may start in slot ``i``: the slot
        start, or the end of its sun wait inside a priced slot. A sun slot
        (``build_day_slots`` caps it at the surplus) never waits."""
        s = ledger[i]
        w = d.sun_waits_until
        if w is None or s.cap_override_w is not None:
            return s.start
        return max(s.start, w)

    def _hours(d: Demand, i: int) -> Any:
        """The hours of slot ``i`` that ``d`` may use."""
        return max(0.0, (ledger[i].end - _begin(d, i)).total_seconds() / 3600.0)

    def _day_grid_ok(d: Any, i: int) -> bool:
        """(#1469) May a Sun + tariff car (``grid_in_sun``) buy dark DAY hour
        ``i`` from the grid? Only when waiting gains nothing: every dark hour
        from here to its deadline has a published price and none is cheaper
        (``thin_sun.waiting_gains_nothing`` — the question the live gate
        asks). Night hours, sun hours and every other demand: yes."""
        s = ledger[i]
        if not ((d.no_cheaper_day or d.grid_in_sun) and s.day
                and s.cap_override_w is None):
            return True
        later = [j for j in idx if j >= i
                 and ledger[j].cap_override_w is None
                 and (d.deadline is None or ledger[j].end <= d.deadline)]
        prices = [_price(d, j) for j in later]
        if any(p is None for p in prices):
            return False
        return waiting_gains_nothing(import_now=_price(d, i),
                                     cheapest_later=min(prices),
                                     need_kwh=d.energy_kwh)

    def _in_time(d: Any, i: int) -> bool:
        s = ledger[i]
        if d.deadline is not None and s.end > d.deadline:
            return False
        if not _day_grid_ok(d, i):
            return False
        begin = _begin(d, i)
        if begin >= s.end:
            return False
        # A cut slot shorter than the minimum run is not used: the load
        # would run past it at the next price. The plan holds it for a
        # later block instead, and execution follows that hold.
        return not (begin > s.start and d.min_run_s > 0
                    and (s.end - begin).total_seconds() < d.min_run_s)

    def _one_price(d: Demand) -> Any:
        """(#1369) No slot of this demand's horizon is cheap: one price."""
        if d.id not in _one_price_memo:
            # (#1372) asked of the price view's helper, same answer
            _one_price_memo[d.id] = not day_has_cheaper(
                _cheap(d, i) for i in idx if _in_time(d, i))
        return _one_price_memo[d.id]

    def _as_cheap_as_cheap(d: Demand, i: int) -> bool:
        """(#1369) Does slot ``i`` cost no more than the cheapest cheap slot
        of this demand's horizon?"""
        if d.id not in _cheap_ref_memo:
            ps = [_price(d, j) for j in idx if _in_time(d, j) and _cheap(d, j)]
            ps = [p for p in ps if p is not None]
            _cheap_ref_memo[d.id] = min(ps) if ps else None
        ref, p = _cheap_ref_memo[d.id], _price(d, i)
        return price_no_dearer(p, ref)    # (#1372) the view's helper

    def _eligible(d: Demand, i: int, price_cap: bool = True) -> bool:
        """May ``d`` use slot ``i``? ``price_cap=False`` (#1362) asks it
        without the demand's price limit: a slot closed only by that limit
        was passed over on price, so it still counts as a dearer choice."""
        if not _in_time(d, i):
            return False
        if price_cap and _too_dear(d, i):
            return False
        if (d.needs_cheap_level and not _cheap(d, i)
                and not (d.unpriced_ok and _price(d, i) is None)):
            # (#1369) a goal: a dark hour will do on a one-price day — and
            # any dark hour that costs no more than the cheapest cheap hour
            # (a flat Sunday before Monday's low tariff: same price, no wait)
            if not (d.one_price_ok
                    and float(getattr(ledger[i], "solar_w", 0.0) or 0.0) <= 0.0
                    and (_one_price(d) or _as_cheap_as_cheap(d, i))):
                return False
        start = _begin(d, i)
        prev = last_block_end.get(d.id)
        if (prev is not None and d.min_gap_s > 0 and start > prev
                and (start - prev).total_seconds() < d.min_gap_s):
            return False
        return True

    def _too_dear(d: Demand, i: int) -> bool:
        """(#1362) A grid slot at or above the demand's price limit. A sun
        slot (``cap_override_w``) is the surplus, not a buy: never closed
        here. An unpriced slot has no price to compare: its own rules
        decide."""
        if d.max_price is None or ledger[i].cap_override_w is not None:
            return False
        p = _price(d, i)
        return p is not None and not float(p) < float(d.max_price)

    def _grid_cell(d: Demand, i: int, want: float) -> tuple[Any, Any] | None:
        """What a grid demand would take from slot ``i`` toward ``want``
        kWh: ``(power_w, run_h)``, or None when the slot cannot serve it.
        The same sizing as the slot-wise path below."""
        h = _hours(d, i)
        if h <= 0 or _price(d, i) is None or not _eligible(d, i):
            return None
        grant = _grant(d, i)
        if grant < max(_W_EPS, float(d.min_power_w)):
            return None
        power = min(grant, max(float(d.min_power_w), want / h * 1000.0))
        return power, min(h, want / (power / 1000.0))

    def _why(d: Demand, i: int, code: str, price: float, power: float = 0.0) -> dict[str, Any]:
        """(#1321) The reason code for a grid block of ``d`` in slot ``i``:
        a sun slot says solar; a price pick says before_deadline when a
        cheaper priced hour lies past the deadline, else ``code``."""
        if ledger[i].cap_override_w is not None:
            # (#1383) a thin sun slot topped up from the grid says so
            # this block's own grid share: its power beyond the sun left
            # BEFORE it was booked (a block fully on sun stays "solar")
            sun_left = max(0.0, float(ledger[i].cap_override_w)
                           - (ledger[i].grid_committed_w - power))
            over = power > sun_left + _W_EPS
            return {"code": "sun_plus_grid" if over else "solar",
                    "params": {}}
        params: dict[str, Any]
        params = {"price": round(float(price), 4)}
        if d.deadline is not None:
            params["deadline"] = d.deadline.isoformat()
            if code == "cheapest_hours" and any(
                    _price(d, j) is not None and _price(d, j) < price
                    and ledger[j].end > d.deadline for j in idx):
                code = "before_deadline"
        if code == "cheapest_hours" and not any(
                _price(d, j) is not None
                and _rank_price(d, j) > _rank_price(d, i) + 1e-9
                and _eligible(d, j, price_cap=False)
                and _grant(d, j) >= max(_W_EPS, float(d.min_power_w))
                for j in idx):
            code = "no_cheaper_hour"   # (#1388) it had no choice, so no "cheapest"
        return {"code": code, "params": params}

    def _extend_block(d: Demand, i: int, want: float) -> Any:
        """(#1388) Grow this demand's block in slot ``i`` by up to ``want``
        kWh within its own power cap and the slot's headroom; the kWh added."""
        k = own_block[(d.id, i)]
        old = allocations[k]
        h = _hours(d, i)
        p_cap = min(float(d.max_power_w), ledger[i].headroom_w + old.power_w)
        add = min(want, p_cap / 1000.0 * h - old.energy_kwh)
        if add <= 1e-9:
            return 0.0
        total = old.energy_kwh + add
        power = min(p_cap, max(float(d.min_power_w), total / h * 1000.0))
        run_h = min(h, total / (power / 1000.0))
        _book_grid(ledger[i], d, power - old.power_w, add)
        allocations[k] = replace(
            old, power_w=power, end=old.start + timedelta(hours=run_h))
        return add

    def _room_at(fill_to: Any, i: int) -> float:
        """(#1388) What a charge in slot ``i`` may add: it lifts every later
        level too, so the highest level from here on must stay under
        ``fill_to``."""
        return cast(float, fill_to - max(level_after_charge(ledger[j])
                             for j in range(i, len(ledger))))

    def _book_grid(s: Any, d: Demand, power: float, e_kwh: float) -> None:
        """(#1377) One bookkeeping for every grid placement: the power is
        spent, and a battery charge also raises the pack's trajectory."""
        s.grid_committed_w += power   # survives trajectory re-walks
        s.headroom_w -= power
        if d.kind == "battery":
            s.batt_in_kwh += e_kwh
            _walk(ledger, initial_soc, floor_kwh,
                  max_discharge_w, peak_limit_w)

    def _cheapest_run(d: Demand, need: float) -> list[tuple[int, Any, Any]] | None:
        """(#1023) The cheapest run of back-to-back priced, eligible slots
        that covers ``need`` within headroom: ``[(i, power_w, run_h)]``, or
        None when no run can. Ties go to the earlier run."""
        best, best_cost = None, None
        for a in idx:
            cells, got, run_cost, prev_end = [], 0.0, 0.0, None
            for b in idx[a:]:
                s = ledger[b]
                if prev_end is not None and _begin(d, b) != prev_end:
                    break
                cell = _grid_cell(d, b, need - got)
                if cell is None:
                    break
                power, run_h = cell
                cells.append((b, power, run_h))
                got += power / 1000.0 * run_h
                run_cost += power / 1000.0 * run_h * float(_price(d, b))
                prev_end = s.end
                if got >= need * FIT_EPS:
                    break
            if got < need * FIT_EPS:
                continue
            if d.min_run_s > 0:
                # (#688) A block shorter than min-run would run min-run.
                short = d.min_run_s / 3600.0 - sum(r for _, _, r in cells)
                if short > 0:
                    b, power, run_h = cells[-1]
                    grown = min(_hours(d, b), run_h + short)
                    run_cost += (power / 1000.0 * (grown - run_h)
                                 * float(_price(d, b)))
                    cells[-1] = (b, power, grown)
            if best is None or run_cost < best_cost - 1e-12:  # type: ignore[operator]  # best_cost is set whenever best is
                best, best_cost = cells, run_cost
        return best

    queue = [(d, False) for d in sorted(
        demands, key=lambda d: (d.priority, d.id))]
    # (#1388) A battery-sourced load packed after a charge lowers the walk
    # the charge's room was read from. Once everything is booked, each
    # room-capped charge reads the FINAL walk again and takes what it
    # missed. Only nights with such a load get a second pass.
    if any(d.source == "battery" for d, _ in queue):
        queue += [(d, True) for d, _ in queue
                  if d.kind == "battery" and d.source != "battery"
                  and d.room_kwh is not None]
    own_block: dict[tuple[str, int], int]
    own_block = {}                  # (demand id, slot) -> allocation index
    first: dict[str, Any]
    first = {}                      # id -> (result index, planned, needed)
    for d, again in queue:
        need = max(0.0, float(d.energy_kwh))
        if again:
            need = max(0.0, need - first[d.id][1])
        fill_to = None
        if d.kind == "battery" and d.source != "battery" and d.room_kwh is not None:
            # (#1388) the pack's room, read where the charge lands (the
            # walked level), not at the stamp: the most any slot can take
            fill_to = float(d.room_kwh) + initial_soc
            need = min(need, max(
                [0.0] + [_room_at(fill_to, i) for i in idx
                         if _in_time(d, i)]))
        planned = 0.0
        relaxed_kwh = 0.0               # (#1081) booked in not-cheap hours
        cost: Any
        cost = 0.0
        cost_known = True               # (#1102) false once an unpriced slot is used
        note = ""
        block_note = ""
        codes: list[Any] = []
        block_code: list[Any] = []
        if (d.late_s > 0 and d.deadline is not None
                and d.source != "battery" and need > 1e-9):
            # (#1023) The late part first: latest slot first, each run
            # ending where the next one starts, the last at the deadline.
            # Never held back for price — an unpublished hour costs 0 here.
            window = d.deadline - timedelta(seconds=d.late_s)
            for i in reversed(idx):
                if need - planned <= 1e-9:
                    break
                s = ledger[i]
                lo, hi = max(_begin(d, i), window), min(s.end, d.deadline)
                span_h = (hi - lo).total_seconds() / 3600.0
                if span_h <= 0 or _too_dear(d, i):     # (#1362)
                    continue
                power = min(float(d.max_power_w), s.headroom_w)
                if power < max(_W_EPS, float(d.min_power_w)):
                    continue
                run_h = min(span_h, (need - planned) / (power / 1000.0))
                if d.min_run_s > 0 and planned <= 1e-9:
                    run_h = min(span_h, max(run_h, d.min_run_s / 3600.0))
                begin = hi - timedelta(hours=run_h)
                _p = _price(d, i)
                if _p is None:
                    late_unpriced = True
                price: float | None
                price = 0.0 if _p is None else float(_p)
                _book_grid(s, d, power, power / 1000.0 * run_h)
                allocations.append(Allocation(
                    demand_id=d.id, start=begin, end=hi, power_w=power,
                    price=price,
                    reason=(f"{d.id}: {power:.0f} W {begin:%H:%M}–{hi:%H:%M} "
                            f"@ {price:.3f} (late charge before departure)"),
                    late=True, code="top_up_late",
                    params={"deadline": d.deadline.isoformat()}))
                last_block_end[d.id] = max(last_block_end.get(d.id, hi), hi)
                planned += power / 1000.0 * run_h
                cost += power / 1000.0 * run_h * price
            # The rest ends before the late window opens.
            d = replace(d, deadline=window)
        block_done = False
        if d.contiguous and d.source != "battery" and need - planned > 1e-9:
            run = _cheapest_run(d, need - planned)
            if run is None:
                block_note = "no single block fits"
                block_code = [("no_block_fits", {})]
            else:
                for i, power, run_h in run:
                    s = ledger[i]
                    begin = _begin(d, i)
                    end = begin + timedelta(hours=run_h)
                    price = float(_price(d, i))
                    _book_grid(s, d, power, power / 1000.0 * run_h)
                    allocations.append(Allocation(
                        demand_id=d.id, start=begin, end=end, power_w=power,
                        price=price,
                        reason=(f"{d.id}: {power:.0f} W {begin:%H:%M}–"
                                f"{end:%H:%M} @ {price:.3f} (one block, "
                                f"headroom left {s.headroom_w:.0f} W)"),
                        **_why(d, i, "one_block", price, power)))
                    last_block_end[d.id] = max(
                        last_block_end.get(d.id, end), end)
                    planned += power / 1000.0 * run_h
                    cost += power / 1000.0 * run_h * price
                block_done = True
        order: Collection[Any]
        order = (idx if d.source == "battery" else _order(d))
        own_rank = ({i: n + 1 for n, i in enumerate(order)}
                    if (d.tariff is not None or d.cop_at is not None)
                    and d.source != "battery" else rank)
        if block_done:
            order = ()                  # the block holds it all
        for i in order:
            if need - planned <= 1e-9:
                break
            s = ledger[i]
            begin = _begin(d, i)
            h = _hours(d, i)
            if h <= 0 or not _eligible(d, i):
                continue
            if again and (d.id, i) in own_block:
                # (#1388) one block per demand per slot: the top-up grows it
                got = _extend_block(d, i, min(need - planned,
                                              _room_at(fill_to, i)))
                planned += got
                cost += got * (allocations[own_block[(d.id, i)]].price or 0.0)
                continue
            if d.source == "battery":
                # From the WALKED state: what the trajectory leaves above the
                # floor after home's ACTUAL battery share this slot (clamped
                # by the walk, not the raw home ask) and draws already booked.
                avail = max(0.0, level_after_charge(s) - floor_kwh
                            - s.home_batt_kwh - s.batt_out_kwh)
                if avail <= 1e-9:
                    continue
                # The discharge limit is a SHARED per-slot bottleneck (decision
                # 2026-07-29): home's battery draw + every booked Tier-2 load
                # sum against the inverter's total — INSTANTANEOUSLY, since
                # allocations start at slot start and overlap. Peak, not
                # average: 500 W home + a 1 kW pump for 30 min + a second
                # 1 kW pump is 2.5 kW while they overlap.
                home_batt_w = ((s.home_batt_kwh / s.hours * 1000.0)
                               if s.hours > 0 else 0.0)
                power_left = max(0.0, max_discharge_w - home_batt_w
                                 - s.batt_out_w)
                # The battery constrains ENERGY (run length) via avail; POWER
                # via the shared budget — a binary 2 kW heater with 1 kWh
                # above the floor runs at 2 kW for 30 min if 2 kW is free.
                grant = min(float(d.max_power_w), power_left)
                want = min(need - planned, avail)
            else:
                grant = _grant(d, i)
                want = need - planned
                if fill_to is not None:
                    want = min(want, _room_at(fill_to, i))
                    if want <= 1e-9:
                        continue
                if d.cheap_only_kwh > 0 and not _cheap(d, i):
                    # (#1081) an hour that is not cheap serves Keep at only
                    want = min(want, need - d.cheap_only_kwh - relaxed_kwh)
                    if want <= 1e-9:
                        continue
            if grant < max(_W_EPS, float(d.min_power_w)):
                continue
            power = min(grant, max(float(d.min_power_w), want / h * 1000.0))
            run_h = min(h, want / (power / 1000.0))
            # (#688) anti-cycle quantization: a shorter run would be HELD to
            # min-run by can_deactivate anyway — plan the truth. A battery
            # run stays energy-capped (execution's reserve gate stops it).
            if d.min_run_s > 0:
                run_h = min(h, max(run_h, d.min_run_s / 3600.0))
                if d.source == "battery":
                    run_h = min(run_h, avail / (power / 1000.0))
            if run_h <= 0:
                continue
            end = begin + timedelta(hours=run_h)
            _p = 0.0 if d.source == "battery" else _slot_price(d, i, power)
            price = None if _p is None else float(_p)   # (#1102) unpriced: unknown
            if price is None:
                cost_known = False
            e_kwh = power / 1000.0 * run_h
            if d.source == "battery":
                s.batt_out_kwh += e_kwh
                s.batt_out_w += power
                _walk(ledger, initial_soc, floor_kwh,
                      max_discharge_w, peak_limit_w)
                why = (f"{d.id}: {power:.0f} W {begin:%H:%M}–{end:%H:%M} "
                       f"from battery (trajectory leaves "
                       f"{max(0.0, s.soc_kwh - floor_kwh):.1f} kWh above floor)")
            else:
                _book_grid(s, d, power, e_kwh)
                why = (f"{d.id}: {power:.0f} W {begin:%H:%M}–{end:%H:%M} "
                       + (f"@ {price:.3f} (slot #{own_rank[i]} cheapest, "
                          if price is not None else "unpriced (no price published, ")
                       + f"headroom left {s.headroom_w:.0f} W)")
            if d.source == "battery":
                code: dict[str, Any]
                code = {"code": "from_battery", "params": {}}
            elif price is None:
                code = {"code": "no_price_yet", "params": {}}
            elif d.needs_cheap_level and _cheap(d, i):
                code = _why(d, i, "cheap_hours", price, power)
            else:
                code = _why(d, i, "cheapest_hours", price, power)
            allocations.append(Allocation(
                demand_id=d.id, start=begin, end=end, power_w=power,
                price=price, reason=why, **code))
            if fill_to is not None:
                own_block[(d.id, i)] = len(allocations) - 1
            last_block_end[d.id] = end
            if d.cheap_only_kwh > 0 and not _cheap(d, i):
                relaxed_kwh += e_kwh
            planned += e_kwh
            cost += e_kwh * (price or 0.0)
        if (need > 1e-9 and planned < need * FIT_EPS and unpriced
                and d.source != "battery"):
            note = (f"{unpriced} slot(s) unpriced — replans when the "
                    f"day-ahead series lands")
            codes = [("unpriced_slots", {"count": unpriced})]
        elif (d.max_price is not None and need > 1e-9
              and planned < need * FIT_EPS
              and any(_too_dear(d, i) and _eligible(d, i, price_cap=False)
                      and _grant(d, i) >= max(_W_EPS, float(d.min_power_w))
                      for i in idx)):
            # (#1362) only hours that cost more than it saves were left
            note = "the rest costs more than it saves"
            codes = [("costs_more_than_saves", {})]
        elif (d.needs_cheap_level and d.tariff is None and need > 1e-9
              and planned < need * FIT_EPS and not d.one_price_ok
              and any(ledger[i].tariff_cheap and not ledger[i].level_cheap
                      and _in_time(d, i) for i in idx)):
            # (#1310) The card's band shows the tariff's rate, so a day with
            # only the off-peak price is cheap there. The gate refuses that
            # day (#994): say so, or the note and the band disagree.
            note = "off-peak hours on a day with one price are not used"
            codes = [("one_price_day", {})]
        elif d.needs_cheap_level and planned == 0 and need > 1e-9:
            if not any(_cheap(d, i) and (d.sun_waits_until is None
                                         or _in_time(d, i)) for i in idx):
                # (#1330) a cheap hour the card shows, left for the sun
                waited = d.sun_waits_until is not None and any(
                    _cheap(d, i) and ledger[i].start < d.sun_waits_until
                    for i in idx)
                note = (f"waits for the sun until {d.sun_waits_until:%H:%M}"
                        if waited else "no cheap window tonight")
                codes = ([("waits_for_sun",
                           {"time": f"{d.sun_waits_until:%H:%M}"})]
                         if waited else [("no_cheap_window", {})])
        if not cost_known:
            note = "; ".join(n for n in (note, "placed in hours with no price yet — cost unknown") if n)
            codes = codes + [("cost_unknown", {})]
        note = "; ".join(n for n in (block_note, note) if n)
        codes = block_code + codes
        status = ("fits" if planned >= need * FIT_EPS or need <= 1e-9
                  else "partial" if planned > 0 else "yields")
        if again:
            at, p0, n0, c0 = first[d.id]
            planned, need = p0 + planned, n0 + need
            cost = (c0 or 0.0) + cost if cost_known and c0 is not None else None
            status = ("fits" if planned >= need * FIT_EPS or need <= 1e-9
                      else "partial" if planned > 0 else "yields")
            results[at] = replace(
                results[at], status=status, planned_kwh=round(planned, 3),
                needed_kwh=round(need, 3),
                est_cost=None if cost is None else round(cost, 4))
            continue
        first[d.id] = (len(results), planned, need,
                       cost if cost_known else None)
        results.append(DemandResult(
            demand_id=d.id, status=status, planned_kwh=round(planned, 3),
            needed_kwh=round(need, 3),
            est_cost=round(cost, 4) if cost_known else None, note=note,
            note_codes=tuple(codes)))

    takeover = takeover_of(ledger)
    allocations.sort(key=lambda a: (a.start, a.demand_id))
    total = (None if any(a.price is None for a in allocations)
             else round(sum(a.energy_kwh * a.price for a in allocations), 4))
    if_now = (None if total is None or late_unpriced
              else _cost_if_now(demands, allocations, ledger, _price))
    return EnergyPlan(
        allocations=tuple(allocations),
        results=tuple(results),
        # (#1102) one unpriced block makes the night's cost unknown, never 0
        total_cost=total,
        fits=all(r.status == "fits" for r in results),
        takeover=takeover,
        cost_if_now=if_now,
    )


def plan_savings(total_cost: Any, device_if_now: float | None, house_cost: Any, has_grid_blocks: bool) -> dict[str, Any]:
    """(#1321) ``{"cost_if_now", "saved"}`` for the published plan.

    ``cost_if_now`` = the plan's grid energy bought from the first slot on at
    full power (``_cost_if_now``) plus the house's own grid draw, which is
    the same either way. ``saved`` = cost_if_now − total_cost: what waiting
    for the planned hours saves on the devices. Rounded to 2 decimals; a
    difference under half a cent is 0. Both None (the sensor leaves them
    out) when a price is unknown or the plan buys nothing from the grid.
    """
    if (not has_grid_blocks or total_cost is None or device_if_now is None
            or house_cost is None):
        return {"cost_if_now": None, "saved": None}
    if_now = round(float(device_if_now) + float(house_cost), 2)
    saved = round(if_now - float(total_cost), 2)
    if abs(saved) < 0.005:
        saved = 0.0
    return {"cost_if_now": if_now, "saved": saved}


def _cost_if_now(demands: list[Demand], allocations: list[Allocation], ledger: list[Any], price_of: Callable[..., Any]) -> float | None:
    """(#1321) The cost of the plan's grid energy bought NOW instead.

    What it compares: for every grid demand, the kWh the plan placed for it,
    run from the first ledger slot onward at the device's full power — what
    the device does with no plan, plugged in and started at once — priced at
    each slot's import price (the demand's own tariff when it has one). On a
    flat tariff this equals the plan's cost. Headroom and anti-cycle limits
    are ignored on this side: it is the "no plan" baseline, not a second
    plan. Battery-source blocks cost 0 on both sides and are left out.

    None when a slot it would use has no price, or the ledger ends before
    the energy is bought.
    """
    by_id = {d.id: d for d in demands}
    placed: dict[str, Any]
    placed = {}
    for a in allocations:
        d = by_id.get(a.demand_id)
        if d is None or d.source == "battery":
            continue
        placed[a.demand_id] = placed.get(a.demand_id, 0.0) + a.energy_kwh
    cost = 0.0
    for did, kwh in placed.items():
        d = by_id[did]
        power_kw = float(d.max_power_w) / 1000.0
        if kwh <= 1e-9:
            continue
        if not power_kw > 0 or power_kw == float("inf"):
            return None
        left = kwh
        for i, s in enumerate(ledger):
            if left <= 1e-9:
                break
            take = min(left, power_kw * s.hours)
            if take <= 0:
                continue
            p = price_of(d, i)
            if p is None:
                return None
            cost += take * float(p)
            left -= take
        if left > 1e-6:
            return None
    return round(cost, 4)


def takeover_of(ledger: list[Any]) -> Any | None:
    """The first slot whose house draw lands on the meter (the battery is done).
    (#1362) Not a kept slot: the house buys there on purpose, the pack is not
    done."""
    return next((s.start for s in (ledger or [])
                 if s.home_grid_w > _W_EPS
                 and not getattr(s, "pack_kept", False)), None)


def house_grid_cost(ledger: list[Any] | None) -> dict[str, Any]:
    """(#1325) What the house itself buys from the grid over the ledger.

    The packer prices only the demands it places. When the battery's walk
    ends before the night does, the house's own meter draw (``home_grid_w``)
    is a cost too, and leaving it out made the night look free. Reporting
    only: no decider reads this.

    Returns ``{"kwh", "cost", "reason"}``. ``cost`` is None when a slot the
    house draws in has no price (``reason`` "unpriced") or there is no
    ledger at all (``reason`` "no_ledger"); 0 kWh is a real answer.
    """
    rows = list(ledger or [])
    if not rows:
        return {"kwh": None, "cost": None, "reason": "no_ledger"}
    kwh = 0.0
    cost = 0.0
    unpriced = False
    for s in rows:
        e = max(0.0, float(s.home_grid_w or 0.0)) * s.hours / 1000.0
        if e <= 1e-6:
            continue
        kwh += e
        if s.price is None:
            unpriced = True
        else:
            cost += e * float(s.price)
    return {
        "kwh": round(kwh, 2),
        "cost": None if unpriced else round(cost, 4),
        "reason": "unpriced" if unpriced else None,
    }


# (#758) ``PriceSlot`` + ``plan_overnight`` lived here as a "compat" flat-slot
# adapter with no production caller — the coordinator builds a real ledger and
# calls ``build_night_ledger`` + ``pack_night``. Two corpora used the adapter,
# so those tests were proving things about a night that cannot happen (every
# slot cheap, no house load, an infinite battery, no peak limit). The adapter
# is now ``tests/synthetic_night.py``, where its assumptions are stated.


def keep_sun_only(allocations: tuple[Any, ...], sun_starts: set[Any], sun_only_ids: list[float | str]) -> tuple[list[Any], list[Any]]:
    """(#1321) A charger whose mode never takes grid power by day (solar
    only, solar + battery) keeps only its blocks in sun slots. Returns the
    kept allocations and the ids left with nothing, so the preview can say
    "not enough sun" instead of drawing a grid charge the mode never makes.
    """
    kept, placed = [], set()
    for a in allocations:
        if a.demand_id in sun_only_ids and a.start not in sun_starts:
            continue
        kept.append(a)
        placed.add(a.demand_id)
    return kept, [d for d in sun_only_ids if d not in placed]
