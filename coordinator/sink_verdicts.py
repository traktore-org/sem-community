"""arc #921 — a sink has a STATE, not a price.

SEM's balance layer reasons about energy. Price already decides WHEN in SEM
(cheap hours, negative-import force charge, the arbitrage floor) through the
LEVEL the tariff provider classifies; it must not start deciding HOW MUCH.
So the arc's one model is a per-cycle verdict per destination a kWh can take:

    OPEN   — energy may go there (the sink's own gates still apply)
    HELD   — it may, but not now: keep the energy where it is
    CLOSED — it may not; for the grid this is ENFORCED by the export guard

Computed ONCE per cycle here, threaded into ``FleetCycleState``, and consumed
by the routers (surplus, decide_battery, the plan). No consumer
re-derives a verdict from a price. Pure: no hass, no clock of its own.

An UNKNOWN price is OPEN, never CLOSED (#925, class 86): "I could not ask" is
not "the meter is hostile", and acting on a missing price would push energy
around for no reason.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Callable, Dict, Optional, Tuple, TYPE_CHECKING, cast
from collections.abc import Mapping
from .price_view import CHEAP_WORDS, answer_for_level  # (#1372)
from ..tariff.value_layer import DEFAULT_EXPORT_VALUE_THRESHOLD, export_not_worth
from . import reason_codes as RC

if TYPE_CHECKING:
    from .battery_adapters.base import BatteryControlAdapter

OPEN = "open"
HELD = "held"
CLOSED = "closed"

SINKS = ("grid_export", "battery", "house", "ev")

#: Tariff levels under which the pack is KEPT rather than spent on the house.
#: (#994) the ONE vocabulary — see coordinator/price_signal.py. An unknown
#: level is not cheap, so a flat tariff never holds the pack.
_KEEP_LEVELS = CHEAP_WORDS


@dataclass(frozen=True)
class SinkVerdict:
    sink: str
    state: str
    reason: str
    until: Optional[datetime] = None
    #: (#1174) why, as a stable code and its numbers — recorded only, left
    #: out of equality (``reason_codes``)
    reason_code: str = field(default="", compare=False)
    reason_params: Dict[str, Any] = field(default_factory=dict, compare=False)

    def to_dict(self) -> Dict[str, Any]:
        out = {"sink": self.sink, "state": self.state, "reason": self.reason,
               "until": self.until.isoformat() if self.until else None}
        # (#1362) why, for a card that words one hold apart from the next;
        # the house only, and left out when it names no code: every other
        # verdict reads as before
        if self.reason_code and self.sink == "house":
            out["code"] = self.reason_code
        return out


def keep_full_tonight(enabled: bool, sun_refills_pack: Optional[bool]) -> bool:
    """(#1439) Keep the battery full until the cheap hours end: the switch is
    on and the coming sun does NOT refill the pack (``False``, or no forecast
    to ask). When the sun refills it anyway the house may use it in the cheap
    hours, and the sun fills the room again. Computed once per cycle by the
    coordinator and handed to the live verdict and to the plan."""
    return bool(enabled) and sun_refills_pack is not True


def keeps_for_dear_hour(rate_cheap: bool, level_cheap: bool,
                        sun_fits: Optional[bool]) -> bool:
    """(#1362) An hour at the tariff's cheap RATE on a day that holds one
    price: a weekend under a two-rate tariff. The day has no
    dearer hour, so its level is "flat" (#994) and the pack fed the house
    at the cheap rate, then stood empty on Monday morning at the dear one.

    Kept when a dearer hour comes (the tariff has one: it has a cheap rate)
    and the sun that arrives before it still fits into the pack
    (``dear_hold.sun_fits_pack``, tracked once per cycle as ``DearHold``). An
    unread forecast keeps nothing: exactly as before. A tariff with one
    rate has no cheap rate, so it never waits (#994 stays fixed). An hour
    whose own day calls it cheap is the #879 hold, not this one."""
    return bool(rate_cheap) and not bool(level_cheap) and sun_fits is True


def house_keeps_pack(house_sink_enabled: bool, cheap: bool,
                     keep_full: bool = False) -> bool:
    """(#879) When the house sink keeps the pack: the switch is on and the
    hour is cheap. (#1362) ONE rule for two readers: the live verdict below
    and the plan's battery walk (``energy_planner.build_night_ledger``).
    The plan let the pack cover the house in a cheap hour the live rule
    kept it in, so the Plan card showed "battery to the house" while SEM
    held the battery and the house bought from the grid.

    (#1439) ``keep_full`` (``keep_full_tonight``) keeps it the same way in a
    cheap hour; the first hour that is not cheap ends the hold."""
    return (bool(house_sink_enabled) or bool(keep_full)) and bool(cheap)


def keeps_full_by_charge(adapter: BatteryControlAdapter, config: Mapping[str, Any] | None = None) -> bool:
    """(#1439) A pack SEM cannot cap but whose grid charge sets a target
    number (a backup reserve): its charge settings can stay on
    to keep it full. The charge path's own writes, nothing new."""
    if adapter is None or not getattr(adapter, "supports_forced_charge", False):
        return False
    cfg = config if isinstance(config, dict) else (
        getattr(adapter, "config", None) or {})
    return bool(str(cfg.get("battery_target_soc_entity") or "").strip())


#: (#1362) the battery modes whose decision reaches the house sink's hold
#: (``decide_battery``: "off" and the two manual modes return before it)
_HOLD_MODES = ("auto", "self_consumption", "allow_arbitrage")


def plan_house_sink(config: Mapping[str, Any], adapters: Any = None, keep_full: bool = False) -> bool:
    """(#1362) Does the plan keep the pack in cheap hours? The switch is on,
    every battery's mode reaches the hold, and every battery SEM has a
    control for can take a 0 W limit. A pack SEM leaves to the inverter
    ("off"), drives by hand, or cannot cap (#1427: no limit entity, no hold
    select, a hold refused lately) is not held live, so a fleet with one
    such pack is planned as before (the walk is fleet-wide). ``adapters``:
    the battery controls by id; none built yet (the first cycles) is no
    gap.

    (#1439) ``keep_full`` (``keep_full_tonight``) keeps the pack too; then a
    pack that cannot take a 0 W limit is still held when its grid charge
    sets a target number (``keeps_full_by_charge``)."""
    cfg = config or {}
    sink = bool(cfg.get("battery_house_sink_enabled", False))
    if not (sink or keep_full):
        return False
    return _fleet_holds(cfg, adapters, keep_full=keep_full)


def plan_peak_hold(config: Any, adapters: Any = None) -> bool:
    """(#970, #1460) Does the plan keep the pack for the peak limit? The
    switch is on and the fleet can be held the way the house sink is
    (``_fleet_holds``): a pack SEM leaves to the inverter, drives by hand or
    cannot cap is not held live, so it is not planned held."""
    cfg = config or {}
    if not bool(cfg.get("battery_peak_hold_enabled", False)):
        return False
    return _fleet_holds(cfg, adapters, keep_full=False)


def _fleet_holds(cfg: Mapping[str, Any], adapters: Any, *, keep_full: bool) -> bool:
    """Every battery's mode reaches the live hold and every battery SEM has
    a control for can take a 0 W limit (or, keeping full, set a target)."""
    one = cfg.get("battery_mode") or "auto"
    modes = cfg.get("battery_modes")
    if not isinstance(modes, (list, tuple)) or not modes:
        modes = [one]
    if not all(str(m or one).lower() in _HOLD_MODES for m in modes):
        return False
    for adapter in (dict(adapters) if isinstance(adapters, dict) else {}).values():
        gap_of = getattr(adapter, "discharge_limit_gap", None)
        try:
            gap = gap_of(0.0) if callable(gap_of) else None
        except Exception:  # noqa: BLE001 — a control that cannot say cannot hold
            return False
        if isinstance(gap, str) and gap:
            if keep_full and keeps_full_by_charge(adapter):
                continue
            return False
    return True


def _money(v: Any) -> str:
    """(#1174) A per-kWh value as the sentence shows it: up to 3 decimals."""
    return f"{round(float(v), 3):g}"


class _Verdicts(dict[str, Any]):
    """A plain dict with one convenience for readers and tests."""

    def state_of(self, sink: str) -> str:
        return cast(str, self[sink].state)


def _level(p: Any) -> str:
    lv = getattr(p, "level", None)
    return str(getattr(lv, "value", lv) or "").lower()


def next_closed_window(now: datetime, upcoming: Any,
                       closed_at: Optional[Callable[[datetime], bool]] = None,
                       ) -> Optional[Tuple[datetime, datetime]]:
    """The first run of NEGATIVE slots at or after ``now`` as ``(start, end)``.

    (#1090) ``closed_at(slot_start)`` replaces the level test when given: on
    a value tariff the meter closes on the export VALUE, and a Dutch import
    curve with energy tax never reads "negative".

    ``end`` is the closing boundary — the first non-negative slot's start, or
    the last negative slot plus its cadence when the curve ends negative. A run
    already in progress starts at ``now``. ``None`` when there is none, when
    the curve is empty, and when it cannot be read — absence is OPEN.
    """
    pts = [p for p in (upcoming or []) if getattr(p, "timestamp", None) is not None]
    pts.sort(key=lambda p: p.timestamp)
    if not pts:
        return None
    gaps = [b.timestamp - a.timestamp for a, b in zip(pts, pts[1:], strict=False)
            if b.timestamp > a.timestamp]
    slot = min(gaps) if gaps else timedelta(hours=1)
    start: Any
    end: Any
    start = end = None
    for p in pts:
        if p.timestamp + slot <= now:
            continue                                   # already over
        if (closed_at(p.timestamp) if closed_at is not None
                else _level(p) == "negative"):
            if start is None:
                start = max(now, p.timestamp)
            end = p.timestamp + slot
        elif start is not None:
            return start, p.timestamp
    return (start, end) if start is not None else None


#: (#970) Once released, the peak hold stays released until the pack has
#: fallen this far under the release level — a level hovering at the mark
#: would otherwise flip the discharge limit with every point.
PEAK_HOLD_RELEASE_BAND_SOC: float = 10.0


def peak_hold_state(verdict: Any) -> str:
    """(#970) What the peak hold said in this house verdict: ``held``,
    ``released``, ``dear_hour``, ``unread``, ``no_limit``, ``no_reading`` —
    or ``""`` when
    the verdict is not the peak hold's."""
    params = getattr(verdict, "reason_params", None)
    return str(params.get("peak_hold", "")) if isinstance(params, dict) else ""


def peak_hold_target_w(verdict: Any) -> Optional[float]:
    """(#970) The import level a HELD peak hold aims at, or ``None``."""
    params = getattr(verdict, "reason_params", None)
    try:
        return float(params["target_w"]) if isinstance(params, dict) else None
    except (KeyError, TypeError, ValueError):
        return None


def peak_hold_keeps(*, dear: bool, target_w: Optional[float],
                    pack_soc: Optional[float], release_soc: float,
                    sun_refills_pack: Optional[bool], released: bool) -> bool:
    """(#970, #1460) THE peak-hold rule, for both readers: the live house
    verdict below and the plan's battery walk (``build_night_ledger``). The
    plan ignored the hold, so the Plan card showed the pack covering the
    house while SEM kept it and the house bought.

    Keeps the pack: a limit is set, the hour is not dear, the pack level was
    read, and the pack is not high with the coming sun (or no forecast)
    to let it go. The live verdict also needs this quarter hour's import
    budget; a plan slot has none yet, so that is a live-only check."""
    if target_w is None or float(target_w) <= 0.0 or dear or pack_soc is None:
        return False
    mark = float(release_soc) - (PEAK_HOLD_RELEASE_BAND_SOC if released else 0.0)
    return not (float(pack_soc) >= mark
                and (sun_refills_pack is None or sun_refills_pack is True))


def peak_hold_verdict(*, level: str, target_w: Optional[float],
                      allowance_known: bool, pack_soc: Optional[float], release_soc: float,
                      sun_refills_pack: Optional[bool], released: bool) -> SinkVerdict:
    """(#970) The house verdict while "keep the battery for the peak limit"
    is on. HELD only on what was read: no limit, an unread level, a dear
    hour, or a high pack the sun refills each leave the house OPEN.
    ``sun_refills_pack`` is three-state: ``None`` is "no forecast", and a
    pack above its buffer is then let go on its level alone."""
    if target_w is None or float(target_w) <= 0.0:
        return SinkVerdict("house", OPEN,
                           "no peak limit set — nothing to hold the import at",
                           reason_params={"peak_hold": "no_limit"})
    if not allowance_known:
        # The slot's budget was not computed this cycle. A hold with no
        # budget under it would cover nothing and let the house buy without
        # a bound — so it does not hold.
        return SinkVerdict("house", OPEN,
                           "this quarter hour's import budget is not known — "
                           "not holding without it",
                           reason_params={"peak_hold": "no_reading"})
    if answer_for_level(level).peak:
        return SinkVerdict("house", OPEN,
                           f"{level} hour — the pack may cover the house",
                           reason_params={"peak_hold": "dear_hour"})
    if pack_soc is None:
        return SinkVerdict("house", OPEN,
                           "battery level not read — not holding on a guess",
                           reason_params={"peak_hold": "unread"})
    if not peak_hold_keeps(
            dear=False, target_w=target_w, pack_soc=pack_soc,
            release_soc=release_soc, sun_refills_pack=sun_refills_pack,
            released=released):
        # (#1460) the one rule above let it go: a high pack, and the sun
        # refills it or there is no forecast to wait for
        if sun_refills_pack is None:
            # No forecast to wait for: a pack above its buffer is spendable.
            return SinkVerdict(
                "house", OPEN,
                f"battery at {float(pack_soc):.0f}%, above its buffer, and no "
                "solar forecast to wait for — the pack covers the house",
                reason_params={"peak_hold": "released"})
        return SinkVerdict(
            "house", OPEN,
            f"battery at {float(pack_soc):.0f}% and the coming sun refills it "
            "— the pack covers the house",
            reason_params={"peak_hold": "released"})
    return SinkVerdict("house", HELD,
                       "kept for the peak limit — the house buys up to "
                       f"{float(target_w):.0f} W",
                       reason_code=RC.BATTERY_PEAK_HOLD,
                       reason_params={"peak_hold": "held",
                                      "target_w": float(target_w)})


def sink_verdicts(*, now: datetime, tariff_level: Optional[str], upcoming: Any,
                  export_rate: Optional[float], export_rate_known: bool,
                  export_guard_enabled: bool,
                  house_sink_enabled: bool, morning_window_enabled: bool,
                  departure: Optional[datetime], morning_hours: float,
                  forecast_refills_pack: bool,
                  export_threshold: float = DEFAULT_EXPORT_VALUE_THRESHOLD,
                  export_at: Optional[Callable[[datetime], Any]] = None,
                  peak_hold_enabled: bool = False,
                  peak_hold_target_w: Optional[float] = None,
                  peak_allowance_known: bool = False,
                  pack_soc: Optional[float] = None,
                  peak_hold_release_soc: float = 75.0,
                  sun_refills_pack: Optional[bool] = False,
                  peak_hold_released: bool = False,
                  keep_full: bool = False,
                  rate_cheap: bool = False,
                  sun_fits: Optional[bool] = None,
                  dear_from: Optional[datetime] = None,
                  saved_for_dearer: bool = False,
                  dearer_from: Optional[datetime] = None,
                  ) -> Dict[str, SinkVerdict]:
    """One verdict per sink. Unknown is OPEN, never CLOSED.

    (#1090) ``export_rate`` is the export VALUE; the meter closes when
    ``export_not_worth`` says so against ``export_threshold``. ``export_at``
    (the value per slot) moves the closed window onto the same rule; without
    it the window follows the NEGATIVE level, as before.

    (#1506) ``saved_for_dearer``: the pack cannot cover every hour until the
    sun refills it and this hour is cheaper than the ones it reaches
    (``save_for_dear.SaveForDear.saves``); ``dearer_from``: the hour it
    waits for. Read only with the house sink on, and only where neither
    the cheap-hour hold nor the peak hold has answered.
    """
    level = str(tariff_level or "").lower()
    out: _Verdicts = _Verdicts()
    readable = export_guard_enabled and export_rate_known and export_rate is not None
    # The grid closes on the EXPORT price's sign — what the meter pays or
    # charges for a kWh leaving the house. On a spot feed-in that is the
    # same curve as the import level; on a static feed-in with a dynamic
    # import it is not, and a negative IMPORT hour must not close the meter
    # for a kWh that still earns 7.5 ct. The level still drives the house.
    # (#1090) One rule for "not worth exporting": value below the threshold.
    # At the default 0.0 that is the old ``< 0.0`` — zero still exports.
    export_negative = readable and bool(export_not_worth(export_rate, export_threshold))

    def _value_closed_at(ts: datetime) -> bool:
        try:
            return bool(export_not_worth(export_at(ts), export_threshold))  # type: ignore[misc]  # used only when export_at is given
        except Exception:  # noqa: BLE001 — an unread slot is OPEN
            return False
    win = (next_closed_window(
        now, upcoming, _value_closed_at if export_at is not None else None)
        if readable else None)

    # grid export — CLOSED only on a READ negative level with the guard on
    if not export_guard_enabled:
        out["grid_export"] = SinkVerdict("grid_export", OPEN, "export guard off",
                                         reason_code=RC.EXPORT_GUARD_OFF)
    elif not export_rate_known:
        out["grid_export"] = SinkVerdict(
            "grid_export", OPEN, "export price unknown — not closing on a guess",
            reason_code=RC.EXPORT_PRICE_UNKNOWN)
    elif export_negative:
        out["grid_export"] = SinkVerdict(
            "grid_export", CLOSED,
            ("export price negative — the meter is closed"
             if export_threshold == DEFAULT_EXPORT_VALUE_THRESHOLD else
             f"export value below {export_threshold:g} — the meter is closed"),
            until=win[1] if win else None,
            reason_code=(RC.EXPORT_NEGATIVE_PRICE
                         if export_threshold == DEFAULT_EXPORT_VALUE_THRESHOLD
                         else RC.EXPORT_NOT_WORTH),
            reason_params=({} if export_threshold == DEFAULT_EXPORT_VALUE_THRESHOLD
                           else {"value": _money(export_rate),
                                 "threshold": _money(export_threshold)}))
    else:
        out["grid_export"] = SinkVerdict(
            "grid_export", OPEN, "export price not negative",
            until=win[0] if win else None,
            reason_code=RC.EXPORT_RELEASED)

    # battery — always OPEN. (#1529) It was HELD ("hold headroom") when a
    # CLOSED window started before the day's sun ended (#926); only charge
    # pacing acted on that, and it is removed, so nothing holds any more.
    out["battery"] = SinkVerdict("battery", OPEN, "fill as the day model says")

    # house — spent on the house in EXPENSIVE hours, kept in CHEAP/NEGATIVE ones (#879)
    # (#970) …and, by its own switch, kept for the peak limit: the house buys
    # up to the limit and the pack covers only the rest (the #1003 floor in
    # ``decide_battery`` — this verdict adds a WHEN, never a second HOW MUCH).
    # It needs a limit to hold at, yields to a dear hour (the pack is worth
    # most there) and to an unread level, and lets go once the pack is high
    # and the coming sun refills it — a full pack could not take that sun.
    _peak = (peak_hold_verdict(
        level=level, target_w=peak_hold_target_w,
        allowance_known=peak_allowance_known, pack_soc=pack_soc,
        release_soc=peak_hold_release_soc, sun_refills_pack=sun_refills_pack,
        released=peak_hold_released) if peak_hold_enabled else None)
    _cheap = answer_for_level(level).is_cheap
    # (#1362) a cheap-rate hour on a one-price day, with a dearer hour ahead
    _wait = keeps_for_dear_hour(rate_cheap, _cheap, sun_fits)
    if house_keeps_pack(house_sink_enabled, _cheap or _wait, keep_full):
        # (#1439) kept by "keep full until the cheap hours end" alone: its
        # own sentence, so the row says why the pack waits
        _kf = bool(keep_full) and not house_sink_enabled
        _hour = (("cheap rate until " + dear_from.strftime("%a %d.%m %H:%M"))
                 if dear_from is not None else "cheap rate, a dearer hour ahead"
                 ) if _wait else f"{level} hour"
        out["house"] = SinkVerdict(
            "house", HELD,
            (f"{_hour}, little sun coming — keep the battery full until "
             "the cheap hours end") if _kf else
            f"{_hour} — let the house import, keep the pack",
            # The Plan card reads ``until`` (and the code) to say "cheap
            # rate until Monday 06:00". A tariff that cannot name the hour
            # (a holiday read from a sensor) leaves it empty.
            until=dear_from if _wait else None,
            reason_code=(RC.BATTERY_KEEP_FULL if _kf
                         else RC.BATTERY_KEPT_FOR_DEAR if _wait else ""))
    elif _peak is not None:
        out["house"] = _peak
    elif house_sink_enabled and saved_for_dearer:
        # (#1506) the house sink's own hold, after the two above: "keep
        # full" alone never starts it, and the peak hold keeps its answer.
        # CAUSE: `saved_for_dearer` is this cycle's `SaveForDear.saves` for
        # the price now: half the house's expected need until the sun covers
        # it is more than the pack holds above its reserve, and this price
        # is under the cut; `dearer_from` is the next slot at the cut.
        _from = ("dearer hours from " + dearer_from.strftime("%H:%M")
                 if dearer_from is not None else "dearer hours ahead")
        out["house"] = SinkVerdict(
            "house", HELD,
            f"{_from} and the pack is too small for them all — let the "
            "house import, keep the pack",
            until=dearer_from, reason_code=RC.BATTERY_SAVED_FOR_DEARER)
    elif not house_sink_enabled:
        out["house"] = SinkVerdict(
            "house", OPEN, "house sink off — inverter self-consumption rule")
    elif level == "flat":
        out["house"] = SinkVerdict(
            "house", OPEN, "flat tariff — no better hour to save it for")
    elif level in ("no_prices", "", "unknown"):
        out["house"] = SinkVerdict(
            "house", OPEN, "no prices to compare — the pack may cover the house")
    else:
        out["house"] = SinkVerdict(
            "house", OPEN, f"{level} hour — the pack may cover the house")

    # ev — a morning window before departure, if the sun refills the pack today (#892)
    if not morning_window_enabled:
        out["ev"] = SinkVerdict("ev", OPEN, "legacy assist rule")
    elif departure is None:
        out["ev"] = SinkVerdict("ev", HELD, "no departure time configured")
    elif not forecast_refills_pack:
        out["ev"] = SinkVerdict("ev", HELD, "forecast will not refill the pack today")
    else:
        opens = departure - timedelta(hours=float(morning_hours or 0.0))
        if now < opens or now >= departure:
            out["ev"] = SinkVerdict("ev", HELD, "outside the morning window", until=opens)
        else:
            out["ev"] = SinkVerdict(
                "ev", OPEN, "morning window — empty the pack into the car", until=departure)
    return out
