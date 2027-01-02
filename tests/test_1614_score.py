"""#1614 — the score: SEM's bill against the best possible.

``best_bill`` picks the pack's hours with the whole stretch known in
advance. These tests check it three ways: against bills worked out by hand,
against every plan there is on a small case, and against the two bills the
simulation makes from the same hours. Then the score built on it.
"""
import itertools
import random

import pytest

from custom_components.solar_energy_management.analytics.simulation.battery_sim import (
    MODEL_BALANCE,
    MODEL_DECISIONS,
    SimParams,
    simulate_period,
)
from custom_components.solar_energy_management.analytics.simulation.best_bill import (
    BestHour,
    best_bill,
)
from custom_components.solar_energy_management.analytics.simulation.hourly_day import (
    HourlyDay,
)
from custom_components.solar_energy_management.tools.replay import score as sc

H = BestHour


def _best(hours, **kw):
    args = {"capacity_kwh": 2.0, "floor_kwh": 0.0, "start_kwh": 0.0,
            "max_charge_kwh": 5.0, "max_discharge_kwh": 5.0,
            "roundtrip": 1.0}
    args.update(kw)
    return best_bill(hours, **args)


# ── bills worked out by hand ──────────────────────────────────────────

def test_one_price_and_no_sun_the_pack_only_empties():
    bill = _best([H(0, 0.5, 0, 0.30, 0.10)] * 4, start_kwh=2.0)
    assert bill.cost == pytest.approx(0.0)
    assert bill.end_kwh == pytest.approx(0.0)
    assert bill.grid_charge_kwh == 0.0


def test_two_rates_charge_in_the_cheap_hours_for_the_dear_ones():
    hours = [H(0, 0.5, 0, 0.20, 0.10)] * 2 + [H(0, 0.5, 0, 0.40, 0.10)] * 4
    bill = _best(hours)
    # 1 kWh for the two cheap hours and 2 kWh into the pack, all at 0.20
    assert bill.cost == pytest.approx(0.20 * 3.0)
    assert bill.grid_charge_kwh == pytest.approx(2.0)


def test_the_sun_is_kept_for_the_evening_when_selling_pays_less():
    hours = [H(3, 0, 0, 0.30, 0.10)] + [H(0, 1, 0, 0.30, 0.10)] * 2
    bill = _best(hours)
    assert bill.cost == pytest.approx(-0.10 * 1.0)   # 1 kWh does not fit
    assert bill.rows[0].battery_charge == pytest.approx(2.0)


def test_the_losses_of_the_pack_are_paid():
    hours = [H(0, 0, 0, 0.20, 0.10)] + [H(0, 1, 0, 0.40, 0.10)] * 2
    bill = _best(hours, roundtrip=0.81)              # 0.9 each way
    # 2 kWh in the cells cost 2 / 0.9 at the plug and give back 1.8
    assert bill.cost == pytest.approx(2 / 0.9 * 0.20 + 0.2 * 0.40)


def test_a_spread_smaller_than_the_losses_is_left_alone():
    hours = [H(0, 0, 0, 0.30, 0.10)] + [H(0, 1, 0, 0.32, 0.10)] * 2
    bill = _best(hours, roundtrip=0.81)
    assert bill.grid_charge_kwh == 0.0
    assert bill.cost == pytest.approx(0.64)


def test_a_small_pack_goes_to_the_dearest_hours():
    hours = [H(0, 0.5, 0, p, 0.10) for p in (0.30, 0.33, 0.33, 0.30)]
    bill = _best(hours, capacity_kwh=1.0, start_kwh=1.0)
    assert [round(r.battery_discharge, 2) for r in bill.rows] == [
        0.0, 0.5, 0.5, 0.0]
    assert bill.cost == pytest.approx(0.30)


def test_the_reserve_is_kept():
    bill = _best([H(0, 1, 0, 0.30, 0.10)] * 3, start_kwh=2.0, floor_kwh=1.5)
    assert bill.end_kwh == pytest.approx(1.5)
    assert bill.cost == pytest.approx(0.30 * 2.5)


def test_the_pack_sells_nothing_to_the_grid():
    # a dear export hour with no need in the house: the pack stays full
    bill = _best([H(0, 0, 0, 0.30, 0.50)] * 2, start_kwh=2.0)
    assert bill.end_kwh == pytest.approx(2.0)
    assert all(r.grid_export == 0.0 for r in bill.rows)


def test_the_charge_power_of_the_pack_bounds_an_hour():
    # room for 2 kWh and a need of 2 kWh: only the power holds it back
    hours = [H(0, 0, 0, 0.20, 0.10)] + [H(0, 2, 0, 0.40, 0.10)]
    bill = _best(hours, max_charge_kwh=0.5)
    assert bill.rows[0].grid_charge == pytest.approx(0.5)
    assert bill.rows[1].battery_discharge == pytest.approx(0.5)


def test_the_discharge_power_of_the_pack_bounds_an_hour():
    # a full pack and a need of 2 kWh: only the power holds it back
    bill = _best([H(0, 2, 0, 0.40, 0.10)], start_kwh=2.0,
                 max_discharge_kwh=0.5)
    assert bill.rows[0].battery_discharge == pytest.approx(0.5)
    assert bill.rows[0].grid_import == pytest.approx(1.5)


def test_house_and_car_share_the_discharge_power():
    # the house takes 0.4 of the 0.5 kWh; the car gets what is left
    bill = _best([H(0, 0.4, 1.0, 0.40, 0.10)], start_kwh=2.0,
                 max_discharge_kwh=0.5)
    assert bill.rows[0].battery_discharge == pytest.approx(0.5)


def test_the_pack_takes_no_more_than_its_room():
    # 3 kWh of sun, a pack with 0.5 kWh of room: the rest is sold
    bill = _best([H(3, 0, 0, 0.30, 0.10), H(0, 2, 0, 0.30, 0.10)],
                 start_kwh=1.5)
    assert bill.rows[0].battery_charge == pytest.approx(0.5)
    assert bill.rows[0].grid_export == pytest.approx(2.5)
    assert bill.rows[0].soc_end_kwh == pytest.approx(2.0)


def test_room_is_made_before_sun_that_costs_money_to_sell():
    # a full pack, then 1 kWh of sun in an hour that pays to take it away:
    # the pack gives 1 kWh to the house first, though that hour is free
    hours = [H(0, 1, 0, 0.0, 0.10), H(1, 0, 0, 0.30, -0.05)]
    bill = _best(hours, start_kwh=2.0)
    assert bill.rows[0].battery_discharge == pytest.approx(1.0)
    assert bill.rows[1].grid_export == pytest.approx(0.0)
    assert bill.cost == pytest.approx(0.0)


def test_a_start_level_above_the_pack_is_the_full_pack():
    bill = _best([H(0, 3, 0, 0.30, 0.10)], start_kwh=9.0)
    assert bill.rows[0].soc_start_kwh == pytest.approx(2.0)
    assert bill.rows[0].battery_discharge == pytest.approx(2.0)


def test_a_charge_from_the_grid_keeps_the_import_limit():
    hours = [H(0, 0, 0, 0.20, 0.10, grid_charge_limit_kwh=0.3),
             H(0, 2, 0, 0.40, 0.10)]
    bill = _best(hours)
    assert bill.rows[0].grid_charge == pytest.approx(0.3)


def test_the_car_takes_the_pack_only_to_its_floor():
    hour = H(0, 0, 1.0, 0.40, 0.10, car_floor_kwh=1.6)
    bill = _best([hour], start_kwh=2.0)
    assert bill.rows[0].battery_discharge == pytest.approx(0.4)


def test_the_share_the_real_pack_left_to_the_grid_stays_there():
    bill = _best([H(0, 1, 0, 0.40, 0.10, uncovered=0.25)], start_kwh=2.0)
    assert bill.rows[0].battery_discharge == pytest.approx(0.75)
    assert bill.rows[0].grid_import == pytest.approx(0.25)


def test_what_the_meter_bought_and_sold_inside_an_hour_is_kept():
    bill = _best([H(0, 0, 0, 0.30, 0.10, two_way=0.5)])
    assert bill.cost == pytest.approx(0.5 * (0.30 - 0.10))
    assert bill.rows[0].grid_import == pytest.approx(0.5)
    assert bill.rows[0].grid_export == pytest.approx(0.5)


def test_the_energy_left_at_the_end_counts_when_it_is_given_a_value():
    hours = [H(0, 0, 0, 0.20, 0.10)]
    assert _best(hours).grid_charge_kwh == 0.0
    assert _best(hours, end_value=0.30).grid_charge_kwh == pytest.approx(2.0)


def test_no_pack_buys_every_deficit_and_sells_every_surplus():
    bill = _best([H(2, 1, 0, 0.30, 0.10), H(0, 1, 0, 0.30, 0.10)],
                 capacity_kwh=0.0)
    assert bill.cost == pytest.approx(-0.10 + 0.30)


# ── against every plan there is ───────────────────────────────────────

STEP = 0.25
LEVELS = [i * STEP for i in range(5)]               # a 1 kWh pack


def _plan_cost(hours, start, plan):
    """The cost of one plan (the level at the end of each hour), or None
    when the pack cannot do it. Written apart from ``best_bill``: no
    losses, so every number is a multiple of the step."""
    level, cost = start, 0.0
    for h, nxt in zip(hours, plan, strict=True):
        net = h.solar - h.home - h.ev
        imp, exp = max(0.0, -net), max(0.0, net)
        if nxt > level:
            sun = min(nxt - level, exp)
            imp += (nxt - level) - sun
            exp -= sun
        elif nxt < level:
            if level - nxt > imp + 1e-9:
                return None                          # no sale from the pack
            imp -= level - nxt
        cost += imp * h.import_rate - exp * h.export_rate
        level = nxt
    return cost


@pytest.mark.parametrize("seed", range(40))
def test_no_plan_on_the_grid_beats_it(seed):
    rnd = random.Random(seed)
    hours = [H(rnd.choice([0, 0, 0.25, 0.75]), rnd.choice([0.25, 0.5, 0.75]),
               0, rnd.choice([0.20, 0.26, 0.31, 0.38]), 0.08)
             for _ in range(5)]
    start = rnd.choice(LEVELS)
    costs = [c for plan in itertools.product(LEVELS, repeat=len(hours))
             if (c := _plan_cost(hours, start, plan)) is not None]
    bill = _best(hours, capacity_kwh=1.0, start_kwh=start, step_kwh=STEP)
    assert bill.cost == pytest.approx(min(costs), abs=1e-9)


# ── against the simulation's own two bills ────────────────────────────

CFG = {"battery_capacity_kwh": 10.0, "battery_reserve_soc": 10.0,
       "electricity_import_rate": 0.30, "electricity_export_rate": 0.08,
       "battery_buffer_soc": 50}


def _day(date, rnd, sun=1.0):
    solar = [0.0] * 24
    for h in range(8, 17):
        solar[h] = max(0.0, sun * rnd.uniform(0.0, 3.0))
    home = [max(0.1, rnd.gauss(0.8, 0.4)) for _ in range(24)]
    ev = [0.0] * 24
    if rnd.random() < 0.4:
        for h in rnd.sample(range(24), 3):
            ev[h] = 3.0
    net = [solar[h] - home[h] - ev[h] for h in range(24)]
    return HourlyDay(
        date=date, solar=solar, home=home, ev=ev,
        grid_import=[max(0.0, -n) for n in net],
        grid_export=[max(0.0, n) for n in net],
        soc_pct=[50.0] * 24, import_rate=[0.30] * 24,
        export_rate=[None] * 24)


def _days(seed, n=4, sun=1.0):
    rnd = random.Random(seed)
    return [_day(f"2026-11-{d:02d}", rnd, sun) for d in range(1, n + 1)]


@pytest.mark.parametrize("shape", list(sc.SHAPES))
@pytest.mark.parametrize("seed", range(6))
def test_the_best_bill_is_never_above_the_other_two(seed, shape):
    rep = sc.score_shape(_days(seed), CFG, sc.SHAPES[shape])
    assert rep["best"] <= rep["none"] + 0.01
    assert rep["best"] <= rep["sem"] + 0.01


def test_the_best_plan_reads_the_hours_the_plain_run_read():
    days = _days(3)
    shape = sc.SHAPES["hourly"]
    cfg = {**CFG, **shape.settings}
    params = SimParams.from_config(cfg, battery_to_ev=False, export_rate=0.08)
    run = [sc.reprice(d, shape) for d in days]
    plain = simulate_period(run, params, cfg, MODEL_BALANCE).days
    hours = sc.best_hours(run, plain, params, cfg)
    assert len(hours) == 24 * len(days)
    assert [h.import_rate for h in hours[:24]] == list(shape.import_rate)
    assert hours[30].home == days[1].home[6]
    # the pack never feeds the car, in all three bills
    assert all(h.car_floor_kwh == 10.0 for h in hours)
    sem = simulate_period(run, params, cfg, MODEL_DECISIONS).days
    assert [d.date for d in sem] == [d.date for d in days]


# ── the score ─────────────────────────────────────────────────────────

def test_the_score_is_the_share_of_the_possible_saving():
    assert sc.score_pct(10.0, 7.0, 6.0) == pytest.approx(75.0)
    assert sc.score_pct(10.0, 10.0, 6.0) == pytest.approx(0.0)


def test_too_little_to_save_gives_no_score():
    # the best bill is off by a few cents: below 1.00 a share says nothing
    assert sc.score_pct(10.0, 9.8, 9.2) is None
    assert sc.score_pct(10.0, 9.8, 8.9) is not None


@pytest.mark.parametrize("mode", sc.MANUAL_MODES)
def test_a_battery_mode_set_by_hand_is_not_scored(mode):
    with pytest.raises(ValueError, match="set by hand"):
        sc.score_shape(_days(1, n=1), {**CFG, "battery_mode": mode},
                       sc.SHAPES["two_rates"])


def test_the_tool_says_why_it_does_not_score_a_mode_set_by_hand(
        tmp_path, capsys, monkeypatch):
    cfg = tmp_path / "cfg.json"
    cfg.write_text('{"battery_mode": "force_discharge"}')
    monkeypatch.setattr(sc, "load_hourly", lambda corpus: _days(1, n=1))
    assert sc.main(["--config", str(cfg), "--corpus", str(tmp_path)]) == 2
    assert "set by hand" in capsys.readouterr().err


def test_one_price_and_no_sun_leaves_nothing_to_save():
    rep = sc.score_shape(_days(1, sun=0.0), CFG, sc.SHAPES["recorded"])
    assert rep["possible"] == pytest.approx(0.0, abs=0.02)
    assert rep["score_pct"] is None


def test_days_that_do_not_follow_each_other_are_separate_runs():
    days = _days(2, n=5)
    del days[2]
    assert [len(r) for r in sc.stretches(days)] == [2, 2]
    rep = sc.score_shape(days, CFG, sc.SHAPES["two_rates"])
    assert rep["stretches"] == 2
    assert rep["days"] == 4


def test_a_shape_lays_its_prices_over_the_day_and_keeps_the_rest():
    day = _days(0, n=1)[0]
    priced = sc.reprice(day, sc.SHAPES["two_rates"])
    assert priced.import_rate[3] == 0.26 and priced.import_rate[12] == 0.36
    assert priced.home == day.home
    assert sc.reprice(day, sc.SHAPES["recorded"]) is day


def test_the_report_names_what_it_does_not_judge():
    rep = sc.score(_days(4, n=2), CFG, ["two_rates"])
    assert rep["modelled"] is True
    assert any("price holds" in line for line in rep["limits"])
    assert any("car" in line for line in rep["limits"])
    row = rep["shapes"][0]["per_day"][0]
    assert set(row) >= {"date", "none", "sem", "best", "end_kwh"}


def test_the_report_prints_one_line_per_shape(capsys):
    rep = sc.score(_days(5, n=2), CFG, ["two_rates", "hourly"])
    sc.print_report(rep, worst=1)
    out = capsys.readouterr().out
    assert "two_rates" in out and "hourly" in out
    assert "Not judged here" in out


# ── days from an export of hourly statistics ──────────────────────────

def _stat_rows(dates, skip=()):
    """An export with a 1 kWh house bought from the grid every hour."""
    rows = {r: [] for r in ("solar", "grid_import", "grid_export", "home",
                            "soc")}
    for d in dates:
        for h in range(24):
            if (d, h) in skip:
                continue
            start = f"{d}T{h:02d}:00:00+00:00"
            rows["solar"].append({"start": start, "change": 0.0})
            rows["grid_import"].append({"start": start, "change": 1.0})
            rows["grid_export"].append({"start": start, "change": 0.0})
            rows["home"].append({"start": start, "change": 1.0})
            rows["soc"].append({"start": start, "mean": 50.0})
    return {"tz": "UTC", "rows": rows}


def test_an_export_of_hourly_statistics_gives_whole_days():
    days = sc.load_statistics(_stat_rows(["2026-07-01", "2026-07-02"]))
    assert [d.date for d in days] == ["2026-07-01", "2026-07-02"]
    assert days[0].total("home") == pytest.approx(24.0)
    assert days[0].soc_pct[5] == 50.0


def test_a_day_with_a_missing_hour_is_left_out_of_the_export():
    fixture = _stat_rows(["2026-07-01", "2026-07-02"],
                         skip={("2026-07-02", 13)})
    assert [d.date for d in sc.load_statistics(fixture)] == ["2026-07-01"]


def test_days_before_the_first_day_asked_for_are_left_out():
    fixture = _stat_rows(["2026-07-01", "2026-07-02", "2026-07-03"])
    days = sc.load_statistics(fixture, since="2026-07-02")
    assert [d.date for d in days] == ["2026-07-02", "2026-07-03"]


def test_the_tool_reads_an_export_in_place_of_the_corpus(tmp_path, capsys):
    import json
    stats = tmp_path / "hourly.json"
    stats.write_text(json.dumps(_stat_rows(["2026-07-01", "2026-07-02"])))
    cfg = tmp_path / "cfg.json"
    cfg.write_text(json.dumps(CFG))
    out = tmp_path / "rep.json"
    assert sc.main(["--config", str(cfg), "--statistics", str(stats),
                    "--shapes", "two_rates", "--report", str(out)]) == 0
    rep = json.loads(out.read_text())
    assert rep["shapes"][0]["days"] == 2
    assert "two_rates" in capsys.readouterr().out


# ── the end of a stretch ──────────────────────────────────────────────

def test_energy_left_at_the_end_counts_at_the_cheapest_hour():
    hours = [H(0, 1, 0, 0.30, 0.1), H(0, 1, 0, 0.20, 0.1)]
    assert sc.end_value_of(hours, 0.9) == pytest.approx(0.18)
    assert sc.end_value_of([], 0.9) == 0.0
    # a price below 0 gives the energy no value below 0
    assert sc.end_value_of([H(0, 1, 0, -0.05, 0.1)], 0.9) == 0.0


@pytest.mark.parametrize("shape", ["two_rates", "hourly"])
def test_the_best_plan_gains_nothing_by_filling_the_pack_at_the_end(shape):
    # one day with no use for the pack after it: the best plan buys no
    # more from the grid than the day's own dear hours need
    rep = sc.score_shape(_days(7, n=1, sun=0.0), CFG, sc.SHAPES[shape])
    day = rep["per_day"][0]
    need = sum(_days(7, n=1, sun=0.0)[0].home) + 9.0
    assert day["best_grid_charge_kwh"] < need
    assert day["end_kwh"][2] <= 1.0 + 1e-6          # at the reserve


def test_the_report_lists_each_stretch_with_its_three_bills():
    days = _days(2, n=5)
    del days[2]
    rep = sc.score_shape(days, CFG, sc.SHAPES["two_rates"])
    assert [(r["from"], r["to"], r["days"]) for r in rep["per_stretch"]] == [
        ("2026-11-01", "2026-11-02", 2), ("2026-11-04", "2026-11-05", 2)]
    assert sum(r["best"] for r in rep["per_stretch"]) == pytest.approx(
        rep["best"], abs=0.01)
