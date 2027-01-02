"""(#1614) The score: SEM's bill against the best possible.

Three bills over the same recorded days, the same pack and the same prices:

* ``none`` — no control: the pack only covers the house and takes the sun
  (``battery_sim`` with ``MODEL_BALANCE``).
* ``sem`` — SEM's real battery decisions (``MODEL_DECISIONS``). Made
  twice: without its price holds (``sem``) and with them (``sem_holds``,
  the verdicts from ``score_holds.HoldMaker``), so the report shows what
  the holds save or cost.
* ``best`` — the pack's hours chosen with the whole stretch known in
  advance (``best_bill``).

``score %`` = (none − sem) / (none − best): the share of the possible
saving that SEM gets. Each bill counts the energy left in the pack at the
end of a stretch at what it saves in the cheapest hour (``end_value_of``).

The days are run under several price shapes (``SHAPES``): the recorded
prices, two rates, hourly prices. A shape also switches on the settings a
home on that tariff has (``Shape.settings``). Which holds are on comes
from the install's settings.

What is NOT judged (said in the report, ``LIMITS``):

* the holds read a perfect forecast: the sun and the house use still to
  come are the recorded hours themselves;
* the car: its hours stay as recorded, and the pack never feeds it, in
  all three bills;
* summer, unless the days come from an export of hourly statistics
  (``--statistics``, ``load_statistics``): the 10 s corpus holds none.

Every number is modelled. Run::

    python -m custom_components.solar_energy_management.tools.replay.score \\
        --corpus ~/sem-replay-corpus --config CFG.json [--report OUT.json]
"""
from __future__ import annotations

import argparse
import inspect
import json
import sys
from dataclasses import dataclass, field, replace
from datetime import date as _date
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence

from ...analytics.simulation.balance import one_way
from ...analytics.simulation.battery_sim import (
    MODEL_BALANCE,
    MODEL_DECISIONS,
    DayResult,
    SimParams,
    _allowed_w,
    consecutive,
    simulate_period,
    uncovered_share,
    uncovered_sums,
)
from ...analytics.simulation.best_bill import (
    DEFAULT_STEP_KWH,
    BestBill,
    BestHour,
    best_bill,
)
from ...analytics.simulation.hourly_day import HOURS, HourlyDay
from ...consts.battery_modes import reserve_soc_of
from .hourly import CORE_INPUTS, _hour_index, recorded_day_to_hourly
from .recorded_day import RecordedDay, corpus_days, load_day

#: below this possible saving (money) a score says nothing: the best
#: bill is off by up to 0.03 on a stretch (the grid of pack levels), which
#: is 3 % of this
MIN_POSSIBLE = 1.0

#: battery modes a person sets by hand. The score judges SEM's own
#: control; a forced sale is also a move the best plan may not make
MANUAL_MODES = ("force_charge", "force_discharge", "off")

#: an hour with at most this share of dark solar or grid readings still
#: counts: the dark seconds count 0 W, a few per cent of the hour at most
DARK_SHARE_OK = 0.15

LIMITS = (
    "SEM's price holds read a perfect forecast: the sun and the house use "
    "still to come are the recorded hours themselves",
    "the night charge is planned without the holds",
    "the export guard and the car's morning window are off",
    "the car's hours stay as recorded; the pack never feeds the car",
    "the days are the ones read: the 10 s corpus holds no summer, an "
    "export of hourly statistics (--statistics) can",
    "every number is modelled",
)


@dataclass(frozen=True)
class Shape:
    """A price shape laid over every day. ``import_rate``: 24 prices, or
    ``None`` for the recorded ones. ``weekend_rate``: the 24 prices of a
    Saturday and a Sunday, when they differ. ``export_rate``: one price, or
    ``None`` for the install's. ``settings``: what a home on this tariff
    has on."""

    name: str
    about: str
    import_rate: Optional[Sequence[float]] = None
    export_rate: Optional[float] = None
    settings: Mapping[str, Any] = field(default_factory=dict)
    weekend_rate: Optional[Sequence[float]] = None

    def rates_on(self, day: _date) -> Optional[Sequence[float]]:
        """The 24 prices of ``day``; ``None``: the recorded ones."""
        if self.weekend_rate is not None and day.weekday() >= 5:
            return self.weekend_rate
        return self.import_rate


_NIGHT_CHARGE = {"battery_charge_scheduler_enabled": True}

SHAPES: Dict[str, Shape] = {s.name: s for s in (
    Shape("recorded", "the recorded prices and the install's own settings"),
    Shape("two_rates", "0.36 from 07:00 to 21:00, else 0.26; night charge on",
          import_rate=[0.26] * 7 + [0.36] * 14 + [0.26] * 3,
          export_rate=0.08, settings=_NIGHT_CHARGE),
    Shape("hourly", "an hourly day: low at night and noon, peaks at 08:00 "
          "and 18:00; night charge on",
          import_rate=[0.24, 0.23, 0.22, 0.22, 0.23, 0.25, 0.29, 0.33,
                       0.34, 0.31, 0.28, 0.26, 0.25, 0.24, 0.25, 0.27,
                       0.31, 0.36, 0.38, 0.37, 0.34, 0.30, 0.27, 0.25],
          export_rate=0.08, settings=_NIGHT_CHARGE),
    Shape("weekend", "two rates on working days (0.36 from 07:00 to 20:00, "
          "else 0.26), 0.26 all weekend; night charge on",
          import_rate=[0.26] * 7 + [0.36] * 13 + [0.26] * 4,
          weekend_rate=[0.26] * 24,
          export_rate=0.08, settings=_NIGHT_CHARGE),
)}

#: the shapes a run scores when none is named; ``weekend`` is asked for
DEFAULT_SHAPES = ("recorded", "two_rates", "hourly")


def reprice(day: HourlyDay, shape: Shape) -> HourlyDay:
    """``day`` under ``shape``'s prices; the recorded ones when it has none."""
    rates = shape.rates_on(_date.fromisoformat(day.date))
    if rates is None:
        return day
    if len(rates) != HOURS:
        raise ValueError(f"{shape.name}: {len(rates)} prices")
    return replace(day, import_rate=[float(p) for p in rates])


def stretches(days: Sequence[HourlyDay]) -> List[List[HourlyDay]]:
    """Runs of days that follow each other, oldest first."""
    out: List[List[HourlyDay]] = []
    for d in sorted(days, key=lambda x: x.date):
        if out and consecutive(out[-1][-1].date, d.date):
            out[-1].append(d)
        else:
            out.append([d])
    return out


def best_hours(days: Sequence[HourlyDay], plain: Sequence[DayResult],
               params: SimParams, cfg: Mapping[str, Any]) -> List[BestHour]:
    """The hours the best plan reads: what the plain run read. ``plain``:
    the ``MODEL_BALANCE`` results of ``days``."""
    allowed = _allowed_w(params)
    cap = float(params.capacity_kwh)
    out: List[BestHour] = []
    grid = deficit = 0.0
    for day, res in zip(days, plain, strict=True):
        g, d = uncovered_sums(day, reserve_soc_of(cfg))
        grid += g
        deficit += d
        unc = uncovered_share(grid, deficit)
        for h, row in enumerate(res.hours):
            need = max(0.0, day.home[h] + row["ev"] - row["solar"])
            out.append(BestHour(
                solar=row["solar"], home=day.home[h], ev=row["ev"],
                import_rate=row["import_rate"],
                export_rate=row["export_rate"],
                uncovered=unc,
                two_way=min(day.grid_import[h], day.grid_export[h]),
                grid_charge_limit_kwh=(
                    None if allowed is None
                    else max(0.0, float(allowed) / 1000.0 - need)),
                # the pack never feeds the car, in all three bills
                car_floor_kwh=cap))
    return out


def end_value_of(hours: Sequence[BestHour], eff: float) -> float:
    """What a kWh left in the pack at the end of a stretch counts for: what
    it saves in the stretch's cheapest hour. At this value no plan gains by
    filling the pack from the grid in its last hours, so a short stretch
    does not flatter the best plan; energy a run happens to end with still
    counts, the same in all three bills."""
    if not hours:
        return 0.0
    return eff * max(0.0, min(h.import_rate for h in hours))


@dataclass
class StretchScore:
    days: List[Dict[str, Any]]
    none: float
    sem: float
    best: float
    sem_grid_charge_kwh: float
    best_grid_charge_kwh: float
    #: SEM with its price holds
    sem_holds: float = 0.0
    sem_holds_grid_charge_kwh: float = 0.0
    #: the tariff provider the holds read
    tariff: str = ""


PricesAfter = Callable[[_date], Sequence[float]]


def prices_after(shape: Shape) -> Optional[PricesAfter]:
    """The shape's import prices on a day after a stretch, for the holds;
    ``None`` for the recorded prices: they end with the stretch."""
    if shape.import_rate is None:
        return None

    def _on(day: _date) -> Sequence[float]:
        return shape.rates_on(day) or ()
    return _on


def score_stretch(days: Sequence[HourlyDay], params: SimParams,
                  cfg: Mapping[str, Any],
                  step_kwh: float = DEFAULT_STEP_KWH,
                  prices_after: Optional[PricesAfter] = None) -> StretchScore:
    """The bills of one stretch, the pack's end counted in each.
    ``prices_after``: the import prices of a day after the stretch, for the
    holds (``None``: the last day's again)."""
    if "verdicts_at" not in inspect.signature(simulate_period).parameters:
        raise ValueError("this tree's hour model takes no sink verdicts: "
                         "it is older than the score's price holds")
    from .score_holds import HoldMaker
    plain = simulate_period(list(days), params, cfg, MODEL_BALANCE).days
    sem = simulate_period(list(days), params, cfg, MODEL_DECISIONS).days
    maker = HoldMaker(days, plain, params, cfg, prices_after=prices_after)
    held = simulate_period(list(days), params, cfg, MODEL_DECISIONS,
                           verdicts_at=maker).days
    eff = one_way(params.roundtrip)
    hours = best_hours(days, plain, params, cfg)
    end_value = end_value_of(hours, eff)
    cap = float(params.capacity_kwh)
    best: BestBill = best_bill(
        hours,
        capacity_kwh=cap,
        floor_kwh=cap * float(params.reserve_pct) / 100.0,
        start_kwh=plain[0].start_kwh,
        max_charge_kwh=float(params.max_charge_w) / 1000.0,
        max_discharge_kwh=float(params.max_discharge_w) / 1000.0,
        roundtrip=params.roundtrip, end_value=end_value, step_kwh=step_kwh)
    rows: List[Dict[str, Any]] = []
    for i, day in enumerate(days):
        part = best.rows[i * HOURS:(i + 1) * HOURS]
        rows.append({
            "date": day.date, "tags": list(day.tags),
            "none": round(plain[i].simulated_cost, 4),
            "sem": round(sem[i].simulated_cost, 4),
            "best": round(sum(r.net_cost for r in part), 4),
            "end_kwh": [round(plain[i].end_kwh, 2), round(sem[i].end_kwh, 2),
                        round(part[-1].soc_end_kwh, 2)],
            "sem_grid_charge_kwh": round(sem[i].grid_charge_kwh, 2),
            "best_grid_charge_kwh": round(
                sum(r.grid_charge for r in part), 2),
            "sem_story": list(sem[i].story),
            # SEM with its price holds
            "sem_holds": round(held[i].simulated_cost, 4),
            "end_kwh_holds": round(held[i].end_kwh, 2),
            "sem_holds_grid_charge_kwh": round(held[i].grid_charge_kwh, 2),
            # hours the house verdict kept the pack, by hold
            "held_hours": dict(maker.held.get(day.date, {})),
            # what the pack gave the house and the car: without, with holds
            "discharge_kwh": [
                round(sem[i].simulated["battery_discharge"], 2),
                round(held[i].simulated["battery_discharge"], 2)],
        })
    return StretchScore(
        days=rows,
        none=sum(r.simulated_cost for r in plain)
        - plain[-1].end_kwh * end_value,
        sem=sum(r.simulated_cost for r in sem) - sem[-1].end_kwh * end_value,
        best=best.cost - best.end_kwh * end_value,
        sem_grid_charge_kwh=sum(r.grid_charge_kwh for r in sem),
        best_grid_charge_kwh=best.grid_charge_kwh,
        sem_holds=sum(r.simulated_cost for r in held)
        - held[-1].end_kwh * end_value,
        sem_holds_grid_charge_kwh=sum(r.grid_charge_kwh for r in held),
        tariff=maker.tariff)


def score_pct(none: float, sem: float, best: float) -> Optional[float]:
    """The share of the possible saving SEM gets, in %; ``None`` when
    there is too little to save to say."""
    possible = none - best
    if possible < MIN_POSSIBLE:
        return None
    return 100.0 * (none - sem) / possible


def score_shape(days: Sequence[HourlyDay], cfg: Mapping[str, Any],
                shape: Shape, step_kwh: float = DEFAULT_STEP_KWH
                ) -> Dict[str, Any]:
    """All stretches of ``days`` under one price shape."""
    the_cfg = {**cfg, **shape.settings}
    mode = str(the_cfg.get("battery_mode") or "")
    if mode in MANUAL_MODES:
        raise ValueError(f"battery mode {mode!r} is set by hand: the score "
                         "judges SEM's own control")
    changes: Dict[str, Any] = {"battery_to_ev": False}
    if shape.export_rate is not None:
        changes["export_rate"] = float(shape.export_rate)
    params = SimParams.from_config(the_cfg, **changes)
    none = sem = best = holds = 0.0
    sem_gc = best_gc = holds_gc = 0.0
    rows: List[Dict[str, Any]] = []
    per_stretch: List[Dict[str, Any]] = []
    tariffs: List[str] = []
    runs = stretches([reprice(d, shape) for d in days])
    for run in runs:
        s = score_stretch(run, params, the_cfg, step_kwh,
                          prices_after(shape))
        per_stretch.append({
            "from": run[0].date, "to": run[-1].date, "days": len(run),
            "none": round(s.none, 4), "sem": round(s.sem, 4),
            "sem_holds": round(s.sem_holds, 4),
            "best": round(s.best, 4), "tariff": s.tariff})
        none += s.none
        sem += s.sem
        holds += s.sem_holds
        best += s.best
        sem_gc += s.sem_grid_charge_kwh
        holds_gc += s.sem_holds_grid_charge_kwh
        best_gc += s.best_grid_charge_kwh
        rows.extend(s.days)
        if s.tariff not in tariffs:
            tariffs.append(s.tariff)
    pct = score_pct(none, sem, best)
    pct_holds = score_pct(none, holds, best)
    held_hours: Dict[str, int] = {}
    for row in rows:
        for kind, n in row["held_hours"].items():
            held_hours[kind] = held_hours.get(kind, 0) + int(n)
    from .score_holds import holds_on
    return {
        "shape": shape.name, "about": shape.about,
        "days": len(rows), "stretches": len(runs),
        "none": round(none, 2), "sem": round(sem, 2), "best": round(best, 2),
        "possible": round(none - best, 2), "got": round(none - sem, 2),
        "score_pct": None if pct is None else round(pct, 1),
        "sem_grid_charge_kwh": round(sem_gc, 1),
        "best_grid_charge_kwh": round(best_gc, 1),
        # the same with SEM's price holds
        "sem_holds": round(holds, 2), "got_holds": round(none - holds, 2),
        "score_pct_holds": None if pct_holds is None else round(pct_holds, 1),
        "sem_holds_grid_charge_kwh": round(holds_gc, 1),
        # what the holds save (+) or cost (−)
        "holds_save": round(sem - holds, 2),
        "holds_on": holds_on(the_cfg),
        "held_hours": held_hours,
        "tariff": tariffs,
        "capacity_kwh": params.capacity_kwh,
        "per_stretch": per_stretch,
        "per_day": rows,
    }


def dark_hours(day: RecordedDay) -> List[int]:
    """The hours with no reading at all, or with more than
    ``DARK_SHARE_OK`` of their solar or grid readings dark."""
    have = [r for r in CORE_INPUTS if day.series.get(r)]
    if len(have) < len(CORE_INPUTS):
        return list(range(HOURS))
    dark = [0] * HOURS
    seen = [0] * HOURS
    for c in day.cycles():
        h = _hour_index(day, c.t)
        seen[h] += 1
        if any(c.dark(r) for r in have):
            dark[h] += 1
    return [h for h in range(HOURS)
            if not seen[h] or dark[h] > DARK_SHARE_OK * seen[h]]


def load_hourly(corpus: Path, *, include_gap: bool = False
                ) -> List[HourlyDay]:
    """The corpus's days as hours. A day with a dark hour (``dark_hours``)
    is left out; a few dark readings inside an hour are not."""
    out = []
    for path in corpus_days(corpus, include_gap=include_gap):
        recorded = load_day(path)
        if dark_hours(recorded):
            continue
        day = recorded_day_to_hourly(recorded)
        day.missing_hours = []
        out.append(day)
    return out


def load_statistics(fixture: Mapping[str, Any], *,
                    since: Optional[str] = None) -> List[HourlyDay]:
    """Days from an export of hourly long-term statistics (the shape
    ``sim_accuracy`` reads: ``{"tz": …, "rows": {role: rows}}``), oldest
    first. Left out: a day with a missing hour, a day whose counters
    jumped, and every day before ``since`` (``YYYY-MM-DD``)."""
    from zoneinfo import ZoneInfo

    from ...analytics.day_tags import clear_sky_envelope
    from ...analytics.simulation.hourly_day import CORE_ROLES, ROLES
    from .sim_accuracy import split_by_day, tag_hourly
    tz = ZoneInfo(fixture.get("tz") or "UTC")
    by_day = split_by_day(fixture["rows"], tz)
    out: List[HourlyDay] = []
    for d in sorted(by_day):
        if since and d < since:
            continue
        roles = by_day[d]
        if any(not roles.get(r) for r in CORE_ROLES):
            continue
        day = HourlyDay.from_statistics(
            {r: roles.get(r) or [] for r in ROLES}, date=d, tz=tz)
        if day.missing_hours or day.counter_jumped:
            continue
        out.append(day)
    yields = {d.date: d.total("solar") for d in out}
    for day in out:
        day.tags = tag_hourly(day, clear_sky_envelope(yields, day.date))
    return out


def score(days: Sequence[HourlyDay], cfg: Mapping[str, Any],
          shapes: Sequence[str] = DEFAULT_SHAPES,
          step_kwh: float = DEFAULT_STEP_KWH) -> Dict[str, Any]:
    return {"modelled": True, "limits": list(LIMITS),
            "shapes": [score_shape(days, cfg, SHAPES[n], step_kwh)
                       for n in shapes]}


def _pct(value: Optional[float]) -> str:
    return "  n/a" if value is None else f"{value:5.1f}"


def _held(hours: Mapping[str, int]) -> str:
    """Held hours by hold, as words."""
    return ", ".join(f"{n} h {kind.replace('_', ' ')}"
                     for kind, n in sorted(hours.items())) or "no hour held"


def print_report(rep: Mapping[str, Any], worst: int = 5,
                 out: Any = None) -> None:
    w = (out or sys.stdout).write
    w("                                           without holds      "
      "with holds\n")
    w("shape       days     none     best possible      SEM  score      "
      "SEM  score  holds save\n")
    for s in rep["shapes"]:
        w(f"{s['shape']:<11} {s['days']:>4}  {s['none']:>7.2f}  "
          f"{s['best']:>7.2f}  {s['possible']:>7.2f}  {s['sem']:>7.2f}  "
          f"{_pct(s['score_pct'])}  {s['sem_holds']:>7.2f}  "
          f"{_pct(s['score_pct_holds'])}  {s['holds_save']:>10.2f}\n")
    for s in rep["shapes"]:
        w(f"\n{s['shape']}: {s['about']}\n")
        w(f"  tariff the holds read: {'; '.join(s['tariff'])}\n")
        w(f"  holds on: {', '.join(s['holds_on']) or 'none'}; "
          f"{_held(s['held_hours'])}\n")
        w(f"  charge from the grid: without holds "
          f"{s['sem_grid_charge_kwh']:.1f}, with holds "
          f"{s['sem_holds_grid_charge_kwh']:.1f}, best "
          f"{s['best_grid_charge_kwh']:.1f} kWh\n")
        rows = sorted(s["per_day"], key=lambda r: r["best"] - r["sem_holds"])
        w("  the days SEM with holds paid most above the best (day cost, "
          "the pack's end not counted)\n")
        for r in rows[:worst]:
            w(f"    {r['date']}  none {r['none']:6.2f}  SEM {r['sem']:6.2f}  "
              f"with holds {r['sem_holds']:6.2f}  best {r['best']:6.2f}  "
              f"{', '.join(r['tags'])}\n")
        rows = sorted(s["per_day"],
                      key=lambda r: -abs(r["sem_holds"] - r["sem"]))
        rows = [r for r in rows if abs(r["sem_holds"] - r["sem"]) >= 0.005]
        if rows:
            w("  the days the holds changed the bill most\n")
        for r in rows[:worst]:
            w(f"    {r['date']}  SEM {r['sem']:6.2f}  with holds "
              f"{r['sem_holds']:6.2f}  ({r['sem_holds'] - r['sem']:+.2f})  "
              f"{_held(r['held_hours'])}; the pack gave "
              f"{r['discharge_kwh'][0]} → {r['discharge_kwh'][1]} kWh\n")
    w("\nNot judged here:\n")
    for line in rep["limits"]:
        w(f"  - {line}\n")


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--corpus", type=Path,
                    default=Path.home() / "sem-replay-corpus")
    ap.add_argument("--statistics", type=Path,
                    help="an export of hourly statistics to read the days "
                         "from, in place of the corpus")
    ap.add_argument("--since", help="with --statistics: the first day")
    ap.add_argument("--config", type=Path, required=True,
                    help="the install's SEM settings (JSON)")
    ap.add_argument("--shapes", default=",".join(DEFAULT_SHAPES),
                    help="of: " + ", ".join(SHAPES))
    ap.add_argument("--step", type=float, default=DEFAULT_STEP_KWH)
    ap.add_argument("--worst", type=int, default=5)
    ap.add_argument("--report", type=Path)
    a = ap.parse_args(argv)
    names = [n for n in a.shapes.split(",") if n]
    unknown = [n for n in names if n not in SHAPES]
    if unknown:
        print(f"score: unknown shape(s) {unknown}", file=sys.stderr)
        return 2
    cfg = json.loads(a.config.expanduser().read_text())
    if a.statistics:
        days = load_statistics(
            json.loads(a.statistics.expanduser().read_text()), since=a.since)
    else:
        days = load_hourly(a.corpus.expanduser())
    if not days:
        print("score: no whole day to read", file=sys.stderr)
        return 2
    try:
        rep = score(days, cfg, names, a.step)
    except ValueError as err:
        print(f"score: {err}", file=sys.stderr)
        return 2
    print_report(rep, a.worst)
    if a.report:
        a.report.expanduser().write_text(json.dumps(rep, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
