"""#1578 — a 10 kWh battery read as 5 kWh: the rest hours were counted.

@bekovan's Huawei pack (2 × 5 kWh) showed a measured size of 5.05 kWh. The
size is kWh per percent of level fall, over nights. But SEM held the pack at
its floor for most of each night, and a Huawei pack at rest reads +15 W (in)
while its own use takes ~24-40 W out of the cells: the level falls
0.3-0.8 % an hour and nothing reaches the house. Those hours added level
fall and no energy (even a little "charge"), so the pack read half its size.

Closure: the night recorder counts the size over the cycles the pack moves
in only (more than ``FULL_IDLE_W`` either way): ``moving_soc_pct``,
``moving_out_kwh``, ``moving_in_kwh``. Once a home has such a night, older
records no longer count for the size.

The stand-in pack below is physical: the level is the cells' energy, read in
whole percent, and the power sensor shows what reaches the inverter. The
main check: the size does not depend on how long the pack rests.
"""
from __future__ import annotations

import math

import pytest

from custom_components.solar_energy_management.coordinator.battery_night import (
    MAX_SAMPLE_GAP_S,
    BatteryNightTracker,
    Sample,
)
from custom_components.solar_energy_management.coordinator.measured_capacity import (
    MIN_SAMPLES,
    capacity_progress,
    measured_capacity,
)

PACK_KWH = 10.0
#: What reaches the inverter of what leaves the cells while it discharges
DELIVERED_SHARE = 0.88
#: The pack's own use at rest, from the cells, and what its sensor reads then
REST_CELL_W = 40.0
REST_READ_W = 15.0          # + = into the pack
STEP_S = 10.0
OLD_FIELDS = ("moving_soc_pct", "moving_out_kwh", "moving_in_kwh")


class Pack:
    """Cells of ``PACK_KWH``; the level is read in whole percent."""

    def __init__(self, soc: float) -> None:
        self.kwh = PACK_KWH * soc / 100.0

    @property
    def soc(self) -> float:
        return float(math.floor(self.kwh / PACK_KWH * 100.0 + 1e-9))

    def sample(self, delivered_w: float, dt: float) -> Sample:
        """One cycle: ``delivered_w`` to the house (0 = at rest)."""
        if delivered_w > 0:
            self.kwh -= delivered_w / DELIVERED_SHARE * dt / 3.6e6
            return Sample(battery_to_home_w=delivered_w,
                          battery_discharge_w=delivered_w,
                          battery_charge_w=0.0, soc=self.soc)
        self.kwh -= REST_CELL_W * dt / 3.6e6
        return Sample(battery_to_home_w=0.0, battery_discharge_w=0.0,
                      battery_charge_w=REST_READ_W, soc=self.soc)


def _night(tr, day, *, active_h, rest_h, delivered_w=700.0, soc=90.0,
           hole_at_h=None, dark_soc_h=None, dark_soc_many=()):
    """One night: ``active_h`` hours delivering, then ``rest_h`` at rest."""
    pack = Pack(soc)
    t = 1_000_000.0 * day
    tr.start(f"2026-12-{day:02d}", outdoor_temp_c=5.0)
    total = active_h + rest_h
    steps = int(total * 3600 / STEP_S)
    for i in range(steps):
        h = i * STEP_S / 3600.0
        t += STEP_S
        if hole_at_h is not None and abs(h - hole_at_h) < STEP_S / 7200.0:
            # a restart: the pack goes on, SEM sees nothing for 20 minutes
            for _ in range(int(1200 / STEP_S)):
                pack.sample(delivered_w if h < active_h else 0.0, STEP_S)
            t += 1200.0
        s = pack.sample(delivered_w if h < active_h else 0.0, STEP_S)
        dark = list(dark_soc_many) + ([dark_soc_h] if dark_soc_h else [])
        if any(a <= h < b for a, b in dark):
            s = Sample(**{**s.__dict__, "soc": None, "soc_available": False})
        tr.tick(t, True, s)
    t += STEP_S
    tr.tick(t, False, pack.sample(0.0, STEP_S))      # morning
    t += 3600.0
    tr.tick(t, True, pack.sample(0.0, STEP_S))       # next night seals it
    return tr.sealed()[-1]


def _nights(rest_h, *, n=MIN_SAMPLES, **kw):
    tr = BatteryNightTracker(reserve_soc=10.0, capacity_kwh=PACK_KWH)
    return [_night(tr, d, rest_h=rest_h, **kw) for d in range(1, n + 1)]


def _old(records):
    """The same nights as a record from before #1578 holds them."""
    return [{k: v for k, v in r.items() if k not in OLD_FIELDS}
            for r in records]


DELIVERED_PER_100 = PACK_KWH * DELIVERED_SHARE   # what 100 % gives the house


class TestRestDoesNotShrinkThePack:
    def test_the_reporters_nights_read_about_half_before(self):
        """Two and a half hours of house, thirteen at rest: the bug."""
        old = measured_capacity(_old(_nights(13.0, active_h=2.5)))
        assert old is not None
        assert old.usable_kwh < 0.75 * DELIVERED_PER_100, old

    def test_the_same_nights_read_the_pack_now(self):
        m = measured_capacity(_nights(13.0, active_h=2.5))
        assert m is not None and m.samples == MIN_SAMPLES
        assert m.usable_kwh == pytest.approx(DELIVERED_PER_100, rel=0.08), m

    @pytest.mark.parametrize("rest_h", [0.5, 4.0, 9.0, 13.0])
    def test_the_size_does_not_follow_the_rest(self, rest_h):
        short = measured_capacity(_nights(0.5, active_h=2.5))
        longer = measured_capacity(_nights(rest_h, active_h=2.5))
        assert short is not None and longer is not None
        assert longer.usable_kwh == pytest.approx(short.usable_kwh, rel=0.06)

    def test_before_the_size_followed_the_rest(self):
        """The old reading is what the fix removes: pin that it moved."""
        short = measured_capacity(_old(_nights(0.5, active_h=2.5)))
        longer = measured_capacity(_old(_nights(13.0, active_h=2.5)))
        assert longer.usable_kwh < 0.8 * short.usable_kwh

    def test_the_record_says_what_it_counted(self):
        rec = _nights(13.0, n=1, active_h=2.5)[0]
        assert rec["moving_out_kwh"] == pytest.approx(0.7 * 2.5, rel=0.01)
        assert rec["moving_in_kwh"] < 0.01           # +15 W at rest left out
        assert rec["charge_kwh"] > 0.15              # the old sum kept it
        span = rec["soc_start"] - rec["soc_morning"]
        assert 0 < rec["moving_soc_pct"] < span - 3.0

    def test_a_night_mostly_at_rest_measures_nothing(self):
        """Level falls at rest, too little while moving: no size from it."""
        recs = _nights(14.0, active_h=1.5)
        for rec in recs:
            assert rec["soc_start"] - rec["soc_morning"] >= 15.0   # old gate passed
        assert capacity_progress(recs) == 0
        assert measured_capacity(recs) is None


class TestOlderRecords:
    def test_only_older_records_read_as_before(self):
        old = _old(_nights(13.0, active_h=2.5))
        m = measured_capacity(old)
        assert m is not None and m.samples == MIN_SAMPLES

    def test_one_new_night_retires_the_older_ones(self):
        """Older nights can only read small; kept, the size stays wrong."""
        old = _old(_nights(13.0, active_h=2.5))
        new = _nights(13.0, n=1, active_h=2.5)
        for r, d in zip(old, range(10, 15), strict=True):
            r["date"] = f"2026-11-{d:02d}"
        mixed = old + new
        assert capacity_progress(mixed) == 1
        assert measured_capacity(mixed) is None       # the saved size, for now

    def test_an_untrainable_new_night_still_retires_them(self):
        old = _old(_nights(13.0, active_h=2.5))
        for r, d in zip(old, range(10, 15), strict=True):
            r["date"] = f"2026-11-{d:02d}"
        new = dict(_nights(13.0, n=1, active_h=2.5)[0], trainable=False)
        assert measured_capacity(old + [new]) is None

    def test_a_backfilled_night_retires_nothing(self):
        """A rebuilt night has no level, so it says nothing either way."""
        old = _old(_nights(13.0, active_h=2.5))
        rebuilt = {"date": "2026-12-20", "drain_kwh": 3.0, "trainable": True,
                   "source": "backfill"}
        assert measured_capacity(old + [rebuilt]) == measured_capacity(old)


class TestCyclesLeftOut:
    def test_a_restart_hole_is_not_counted(self):
        """The level fell across the hole; no energy was seen. Neither counts."""
        plain = _nights(6.0, n=1, active_h=2.5)[0]
        holed = _nights(6.0, n=1, active_h=2.5, hole_at_h=1.0)[0]
        plain_ratio = plain["moving_out_kwh"] / plain["moving_soc_pct"]
        holed_ratio = holed["moving_out_kwh"] / holed["moving_soc_pct"]
        assert holed["moving_out_kwh"] < plain["moving_out_kwh"]
        assert holed_ratio == pytest.approx(plain_ratio, rel=0.08)

    def test_a_dark_level_inside_a_run_is_compared_across(self):
        """The level was dark for an hour while the pack worked: fall and
        energy both count when it returns (review: energy alone read the
        pack 1.5 times its size)."""
        rec = _nights(6.0, n=1, active_h=2.5, dark_soc_h=(0.5, 1.5))[0]
        plain = _nights(6.0, n=1, active_h=2.5)[0]
        assert rec["moving_soc_pct"] == pytest.approx(
            plain["moving_soc_pct"], abs=1.0)
        assert rec["moving_out_kwh"] == pytest.approx(
            plain["moving_out_kwh"], rel=0.01)

    def test_a_dark_level_across_the_stop_counts_neither(self):
        """Dark from half an hour before the stop to half an hour after:
        which part fell while moving is not known, so none of it counts."""
        rec = _nights(6.0, n=1, active_h=2.5, dark_soc_h=(2.0, 3.0))[0]
        plain = _nights(6.0, n=1, active_h=2.5)[0]
        assert rec["moving_soc_pct"] < plain["moving_soc_pct"] - 2.0
        assert rec["moving_out_kwh"] < plain["moving_out_kwh"] - 0.3
        ratio = rec["moving_out_kwh"] / rec["moving_soc_pct"]
        assert ratio == pytest.approx(
            plain["moving_out_kwh"] / plain["moving_soc_pct"], rel=0.1)

    def test_short_level_blips_read_no_bigger(self):
        """A modbus level that drops out 60 s every 5 minutes."""
        blips = [(k / 12.0, k / 12.0 + 1 / 60.0) for k in range(42)]
        tr = BatteryNightTracker(reserve_soc=10.0, capacity_kwh=PACK_KWH)
        recs = [_night(tr, d, active_h=3.5, rest_h=6.0, dark_soc_many=blips)
                for d in range(1, MIN_SAMPLES + 1)]
        m = measured_capacity(recs)
        assert m is not None
        assert m.usable_kwh <= DELIVERED_PER_100 * 1.05, m

    def test_watts_held_through_a_blip_do_not_count(self):
        """The power drops out as the pack stops; the last watts are held
        for the night's drain, but the size counts none of them."""
        tr = BatteryNightTracker(reserve_soc=10.0, capacity_kwh=PACK_KWH)
        pack = Pack(90.0)
        tr.start("2026-12-01", outdoor_temp_c=5.0)
        t = 0.0
        for _ in range(int(3600 / STEP_S)):
            t += STEP_S
            tr.tick(t, True, pack.sample(700.0, STEP_S))
        moved = tr.to_dict()["moving_out_j"]
        for _ in range(int(240 / STEP_S)):              # stopped, watts dark
            t += STEP_S
            s = pack.sample(0.0, STEP_S)
            tr.tick(t, True, Sample(**{**s.__dict__, "measured": False}))
        assert tr.to_dict()["moving_out_j"] == moved
        assert tr.to_dict()["drain_j"] > moved             # the drain held them


def _profile_night(tr, day, watts, hours, *, soc_lag_s=0.0, power_lag_s=0.0,
                   soc=90.0, soc_every_s=None):
    """A night from ``watts(h)`` (W to the house, < 0 = charge). The level
    and the power may each reach SEM late, by their own lag."""
    pack = Pack(soc)
    t = 1_000_000.0 * day
    tr.start(f"2026-12-{day:02d}", outdoor_temp_c=5.0)
    socs, pw = [], []
    for i in range(int(hours * 3600 / STEP_S)):
        h = i * STEP_S / 3600.0
        t += STEP_S
        w = watts(h)
        if w >= 0:
            pack.sample(w, STEP_S)
        else:
            pack.kwh += -w * DELIVERED_SHARE * STEP_S / 3.6e6
        socs.append(pack.soc)
        pw.append(w)
        level = socs[max(0, len(socs) - 1 - int(soc_lag_s / STEP_S))]
        if soc_every_s:                      # the value shown stays put
            every = int(soc_every_s / STEP_S)
            level = socs[(len(socs) - 1) // every * every]
        seen = pw[max(0, len(pw) - 1 - int(power_lag_s / STEP_S))]
        tr.tick(t, True, Sample(
            battery_to_home_w=max(seen, 0.0),
            battery_discharge_w=max(seen, 0.0),
            battery_charge_w=-seen if seen < 0 else (
                0.0 if seen > 0 else REST_READ_W),
            soc=level))
    tr.tick(t + STEP_S, False, Sample(soc=pack.soc))
    tr.tick(t + 3600.0, True, Sample(soc=pack.soc))
    return tr.sealed()[-1]


def _bursts(on_min, off_min, w=1000.0):
    period = (on_min + off_min) / 60.0
    return lambda h: w if (h % period) < on_min / 60.0 else 0.0


class TestSensorsThatLag:
    """Review: a level that reaches SEM late (or watts that do) must not
    read the pack big — every burst would lose a bit of its fall."""

    @pytest.mark.parametrize("on_min,off_min", [(30, 30), (10, 20), (4, 16)])
    @pytest.mark.parametrize("lag", [("soc", 60.0), ("soc", 120.0),
                                     ("soc", 240.0), ("power", 60.0),
                                     ("power", 240.0)])
    def test_bursts_read_no_bigger(self, on_min, off_min, lag):
        kind, lag_s = lag
        tr = BatteryNightTracker(reserve_soc=10.0, capacity_kwh=PACK_KWH)
        recs = [_profile_night(tr, d, _bursts(on_min, off_min), 10.0,
                               soc_lag_s=lag_s if kind == "soc" else 0.0,
                               power_lag_s=lag_s if kind == "power" else 0.0)
                for d in range(1, MIN_SAMPLES + 1)]
        m = measured_capacity(recs)
        assert m is not None
        assert m.usable_kwh <= DELIVERED_PER_100 * 1.04, m
        assert m.usable_kwh >= DELIVERED_PER_100 * 0.85, m


    @pytest.mark.parametrize("lag_s", [360.0, 420.0])
    def test_a_level_later_than_five_minutes(self, lag_s):
        """Second review: the run's own fall arrived after the window."""
        tr = BatteryNightTracker(reserve_soc=10.0, capacity_kwh=PACK_KWH)
        recs = [_profile_night(tr, d, _bursts(5, 15, 1500.0), 10.0,
                               soc_lag_s=lag_s)
                for d in range(1, MIN_SAMPLES + 1)]
        m = measured_capacity(recs)
        assert m is not None
        assert m.usable_kwh <= DELIVERED_PER_100 * 1.06, m

    def test_a_level_refreshed_every_fifteen_minutes(self):
        """A cloud level: the same value until it jumps, 900 s apart."""
        tr = BatteryNightTracker(reserve_soc=10.0, capacity_kwh=PACK_KWH)
        recs = [_profile_night(tr, d, _bursts(5, 15, 1500.0), 10.0,
                               soc_every_s=900.0)
                for d in range(1, MIN_SAMPLES + 1)]
        m = measured_capacity(recs)
        assert m is None or m.usable_kwh <= DELIVERED_PER_100 * 1.06, m


class TestTheBudgetNeverSpendsAboveTheSavedSize:
    """Later still (10 minutes, in short bursts) the level can read the pack
    big. The budget then keeps the saved size: this reader is there to find
    a pack that gives less, never to spend more."""

    def test_a_late_level_reads_big_but_the_budget_keeps_the_saved_size(self):
        from custom_components.solar_energy_management.coordinator.measured_capacity import (  # noqa: E501
            budget_size,
        )
        tr = BatteryNightTracker(reserve_soc=10.0, capacity_kwh=PACK_KWH)
        recs = [_profile_night(tr, d, _bursts(5, 15, 1500.0), 10.0,
                               soc_lag_s=600.0)
                for d in range(1, MIN_SAMPLES + 1)]
        m = measured_capacity(recs)
        assert m is not None and m.usable_kwh > PACK_KWH     # the limit
        assert budget_size(m, PACK_KWH) == PACK_KWH

    @pytest.mark.parametrize("saved,measured,want", [
        (10.0, 5.05, 5.05), (10.0, 8.8, 8.8), (10.0, 12.0, 10.0),
        (None, 8.8, 8.8), (0.0, 8.8, 8.8), ("x", 8.8, 8.8),
        (10.0, None, 10.0), (None, None, None), (float("nan"), None, None),
    ])
    def test_budget_size(self, saved, measured, want):
        from custom_components.solar_energy_management.coordinator.measured_capacity import (  # noqa: E501
            MeasuredCapacity,
            budget_size,
        )
        cap = None if measured is None else MeasuredCapacity(
            kwh_per_pct=measured / 100.0, usable_kwh=measured, samples=5,
            reason="")
        assert budget_size(cap, saved) == want

    def test_the_budget_reads_it(self):
        import ast
        import pathlib

        src = (pathlib.Path(__file__).resolve().parents[1]
               / "coordinator" / "analytics_cycle.py").read_text()
        tree = ast.parse(src)
        sets = [n for n in ast.walk(tree) if isinstance(n, ast.Assign)
                and any(getattr(t, "id", None) == "usable_kwh"
                        for t in n.targets)]
        assert len(sets) == 1
        call = sets[0].value
        assert isinstance(call, ast.Call) and call.func.id == "budget_size"


class TestLoadNearTheLine:
    def test_a_house_at_90_to_110_watts_reads_right(self):
        """Second review: rest cycles that feed the house joined a run with
        their fall but not their energy, and read a pack half its size."""
        def watts(h):
            if h < 2.0:
                return 700.0
            return 110.0 if int(h * 30) % 2 else 90.0     # 2 min each
        tr = BatteryNightTracker(reserve_soc=10.0, capacity_kwh=PACK_KWH)
        recs = [_profile_night(tr, d, watts, 14.0)
                for d in range(1, MIN_SAMPLES + 1)]
        m = measured_capacity(recs)
        assert m is not None
        assert m.usable_kwh == pytest.approx(DELIVERED_PER_100, rel=0.06), m


class TestChargeAtNight:
    def test_a_grid_charge_is_counted_in_and_the_night_refused(self):
        """An hour of 1.5 kW in at midnight: the size sees it go in."""
        def watts(h):
            return 700.0 if h < 3.0 else (-1500.0 if 5.0 <= h < 6.0 else 0.0)
        tr = BatteryNightTracker(reserve_soc=10.0, capacity_kwh=PACK_KWH)
        rec = _profile_night(tr, 1, watts, 10.0)
        assert rec["moving_in_kwh"] == pytest.approx(1.5, rel=0.01)
        assert capacity_progress([rec]) == 0


class TestRestart:
    def test_mid_night_restore_keeps_the_count(self):
        tr = BatteryNightTracker(reserve_soc=10.0, capacity_kwh=PACK_KWH)
        pack = Pack(90.0)
        tr.start("2026-12-01", outdoor_temp_c=5.0)
        t = 0.0
        for _ in range(int(3600 / STEP_S)):
            t += STEP_S
            tr.tick(t, True, pack.sample(700.0, STEP_S))
        state = tr.to_dict()
        again = BatteryNightTracker(reserve_soc=10.0, capacity_kwh=PACK_KWH)
        again.from_dict(state)
        assert again.to_dict()["moving_out_j"] == pytest.approx(
            state["moving_out_j"])
        assert again.to_dict()["moving_soc"] == pytest.approx(state["moving_soc"])
        assert again.to_dict()["last_soc"] == state["last_soc"]
        assert again.to_dict()["moving_known"] is True

    def test_a_night_from_an_older_store_has_no_size(self):
        tr = BatteryNightTracker(reserve_soc=10.0, capacity_kwh=PACK_KWH)
        pack = Pack(90.0)
        tr.start("2026-12-01", outdoor_temp_c=5.0)
        t = 0.0
        for _ in range(int(3600 / STEP_S)):
            t += STEP_S
            tr.tick(t, True, pack.sample(700.0, STEP_S))
        state = {k: v for k, v in tr.to_dict().items()
                 if k not in ("moving_soc", "moving_out_j", "moving_in_j",
                              "last_soc", "moving_known")}
        again = BatteryNightTracker(reserve_soc=10.0, capacity_kwh=PACK_KWH)
        again.from_dict(state)
        for _ in range(int(3600 / STEP_S)):
            t += STEP_S
            again.tick(t, True, pack.sample(700.0, STEP_S))
        again.tick(t + STEP_S, False, pack.sample(0.0, STEP_S))
        again.tick(t + 3600.0, True, pack.sample(0.0, STEP_S))
        rec = again.sealed()[-1]
        assert all(rec[k] is None for k in OLD_FIELDS)

    @pytest.mark.parametrize("field", ["moving_soc", "moving_out_j",
                                       "moving_in_j"])
    def test_one_damaged_count_makes_the_night_unknown(self, field):
        """Review: a bad level count beside a good energy read big."""
        state = {"phase": "night", "date": "2026-12-01", "moving_soc": 20.0,
                 "moving_out_j": 7.2e6, "moving_in_j": 0.0, field: "x"}
        tr = BatteryNightTracker(reserve_soc=10.0, capacity_kwh=PACK_KWH)
        tr.from_dict(state)
        assert tr.to_dict()["moving_known"] is False
        assert all(tr._record()[k] is None for k in OLD_FIELDS)

    @pytest.mark.parametrize("junk", [None, "x", float("nan"), True])
    def test_a_damaged_store_counts_zero(self, junk):
        tr = BatteryNightTracker(reserve_soc=10.0, capacity_kwh=PACK_KWH)
        tr.from_dict({"phase": "night", "date": "2026-12-01",
                      "moving_out_j": junk, "moving_in_j": junk,
                      "moving_soc": junk, "last_soc": junk})
        d = tr.to_dict()
        assert d["moving_out_j"] == 0.0 and d["moving_soc"] == 0.0
        assert d["last_soc"] is None


def test_the_hole_test_uses_a_real_hole():
    """Guard for the stand-in: 20 minutes is more than the gap limit."""
    assert 1200.0 > MAX_SAMPLE_GAP_S


class TestDiagnosticsShowTheNights:
    """The download holds the nights the size is read from: without them a
    size that read half took seven rounds of screenshots."""

    def test_the_nights_and_the_size_are_in_the_file(self):
        from types import SimpleNamespace

        from custom_components.solar_energy_management.diagnostics import (
            _battery_size_view,
        )
        tr = BatteryNightTracker(reserve_soc=10.0, capacity_kwh=PACK_KWH)
        for d in range(1, MIN_SAMPLES + 1):
            _night(tr, d, active_h=2.5, rest_h=13.0)
        view = _battery_size_view(SimpleNamespace(_battery_night=tr))
        assert view["nights_counted"] == MIN_SAMPLES
        assert view["measured_kwh"] == measured_capacity(
            tr.capacity_records()).usable_kwh
        assert len(view["nights"]) == MIN_SAMPLES
        night = view["nights"][-1]
        assert night["moving_out_kwh"] > 0 and night["soc_start"] > 0
        assert not any(isinstance(v, str) and "." in v and "_" in v
                       for n in view["nights"] for v in n.values())  # no ids

    def test_no_battery_and_a_broken_tracker(self):
        from types import SimpleNamespace

        from custom_components.solar_energy_management.diagnostics import (
            _battery_size_view,
        )
        assert _battery_size_view(SimpleNamespace()) == {"nights": []}
        broken = SimpleNamespace(_battery_night=SimpleNamespace(
            capacity_records=None))
        assert "error" in _battery_size_view(broken)

    def test_the_section_is_wired_into_the_download(self):
        import ast
        import pathlib

        src = pathlib.Path(__file__).resolve().parents[1] / "diagnostics.py"
        tree = ast.parse(src.read_text())
        keys = [k.value for node in ast.walk(tree) if isinstance(node, ast.Dict)
                for k, v in zip(node.keys, node.values, strict=True)
                if isinstance(k, ast.Constant) and isinstance(v, ast.Call)
                and getattr(v.func, "id", None) == "_battery_size_view"]
        assert keys == ["battery_size"]
