"""(#1614) The score: SEM's bill against the best possible.

Three bills over the same recorded days, the same pack and the same prices:

* ``none`` — no control: the pack only covers the house and takes the sun
  (``battery_sim`` with ``MODEL_BALANCE``).
* ``sem`` — SEM's real battery decisions (``MODEL_DECISIONS``).
* ``best`` — the pack's hours chosen with the whole stretch known in
  advance (``best_bill``).

``score %`` = (none − sem) / (none − best): the share of the possible
saving that SEM gets. Each bill counts the energy left in the pack at the
end of a stretch at what it saves in the cheapest hour (``end_value_of``).

The days are run under several price shapes (``SHAPES``): the recorded
prices, two rates, hourly prices. A shape also switches on the settings a
home on that tariff has (``Shape.settings``).

What this piece does NOT judge yet (said in the report, ``LIMITS``):

* the price holds (house sink, save for the dearest hours): the hour model
  gives SEM no price verdicts, so SEM runs without them here;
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
import json
import sys
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence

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
    "SEM runs without its price holds here (house sink, save for the "
    "dearest hours)",
    "the car's hours stay as recorded; the pack never feeds the car",
    "the days are the ones read: the 10 s corpus holds no summer, an "
    "export of hourly statistics (--statistics) can",
    "every number is modelled",
)


@dataclass(frozen=True)
class Shape:
    """A price shape laid over every day. ``import_rate``: 24 prices, or
    ``None`` for the recorded ones. ``export_rate``: one price, or ``None``
    for the install's. ``settings``: what a home on this tariff has on."""

    name: str
    about: str
    import_rate: Optional[Sequence[float]] = None
    export_rate: Optional[float] = None
    settings: Mapping[str, Any] = field(default_factory=dict)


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
)}


def reprice(day: HourlyDay, shape: Shape) -> HourlyDay:
    """``day`` under ``shape``'s prices; the recorded ones when it has none."""
    if shape.import_rate is None:
        return day
    if len(shape.import_rate) != HOURS:
        raise ValueError(f"{shape.name}: {len(shape.import_rate)} prices")
    return replace(day, import_rate=[float(p) for p in shape.import_rate])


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


def score_stretch(days: Sequence[HourlyDay], params: SimParams,
                  cfg: Mapping[str, Any],
                  step_kwh: float = DEFAULT_STEP_KWH) -> StretchScore:
    """The three bills of one stretch, the pack's end counted in each."""
    plain = simulate_period(list(days), params, cfg, MODEL_BALANCE).days
    sem = simulate_period(list(days), params, cfg, MODEL_DECISIONS).days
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
        })
    return StretchScore(
        days=rows,
        none=sum(r.simulated_cost for r in plain)
        - plain[-1].end_kwh * end_value,
        sem=sum(r.simulated_cost for r in sem) - sem[-1].end_kwh * end_value,
        best=best.cost - best.end_kwh * end_value,
        sem_grid_charge_kwh=sum(r.grid_charge_kwh for r in sem),
        best_grid_charge_kwh=best.grid_charge_kwh)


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
    none = sem = best = 0.0
    sem_gc = best_gc = 0.0
    rows: List[Dict[str, Any]] = []
    per_stretch: List[Dict[str, Any]] = []
    runs = stretches([reprice(d, shape) for d in days])
    for run in runs:
        s = score_stretch(run, params, the_cfg, step_kwh)
        per_stretch.append({
            "from": run[0].date, "to": run[-1].date, "days": len(run),
            "none": round(s.none, 4), "sem": round(s.sem, 4),
            "best": round(s.best, 4)})
        none += s.none
        sem += s.sem
        best += s.best
        sem_gc += s.sem_grid_charge_kwh
        best_gc += s.best_grid_charge_kwh
        rows.extend(s.days)
    pct = score_pct(none, sem, best)
    return {
        "shape": shape.name, "about": shape.about,
        "days": len(rows), "stretches": len(runs),
        "none": round(none, 2), "sem": round(sem, 2), "best": round(best, 2),
        "possible": round(none - best, 2), "got": round(none - sem, 2),
        "score_pct": None if pct is None else round(pct, 1),
        "sem_grid_charge_kwh": round(sem_gc, 1),
        "best_grid_charge_kwh": round(best_gc, 1),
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
          shapes: Sequence[str] = tuple(SHAPES),
          step_kwh: float = DEFAULT_STEP_KWH) -> Dict[str, Any]:
    return {"modelled": True, "limits": list(LIMITS),
            "shapes": [score_shape(days, cfg, SHAPES[n], step_kwh)
                       for n in shapes]}


def print_report(rep: Mapping[str, Any], worst: int = 5,
                 out: Any = None) -> None:
    w = (out or sys.stdout).write
    w("shape       days  none     SEM      best     possible  got      "
      "score   grid charge SEM / best\n")
    for s in rep["shapes"]:
        pct = "  n/a" if s["score_pct"] is None else f"{s['score_pct']:5.1f}"
        w(f"{s['shape']:<11} {s['days']:>4}  {s['none']:>7.2f}  "
          f"{s['sem']:>7.2f}  {s['best']:>7.2f}  {s['possible']:>8.2f}  "
          f"{s['got']:>7.2f}  {pct} %  {s['sem_grid_charge_kwh']:>7.1f} / "
          f"{s['best_grid_charge_kwh']:.1f} kWh\n")
    for s in rep["shapes"]:
        rows = sorted(s["per_day"], key=lambda r: r["best"] - r["sem"])
        w(f"\n{s['shape']}: the days SEM paid most above the best "
          "(day cost, the pack's end not counted)\n")
        for r in rows[:worst]:
            w(f"  {r['date']}  none {r['none']:6.2f}  SEM {r['sem']:6.2f}  "
              f"best {r['best']:6.2f}  grid charge {r['sem_grid_charge_kwh']}"
              f" / {r['best_grid_charge_kwh']} kWh  "
              f"{', '.join(r['tags'])}\n")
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
    ap.add_argument("--shapes", default=",".join(SHAPES))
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
