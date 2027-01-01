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
           hole_at_h=None, dark_soc_h=None):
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
        if dark_soc_h is not None and dark_soc_h[0] <= h < dark_soc_h[1]:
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
        assert rec["moving_in_kwh"] == 0.0           # +15 W at rest left out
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

    def test_a_dark_level_is_not_compared_across(self):
        """The level was dark while the pack worked: that fall is not seen."""
        rec = _nights(6.0, n=1, active_h=2.5, dark_soc_h=(0.5, 1.5))[0]
        plain = _nights(6.0, n=1, active_h=2.5)[0]
        assert rec["moving_soc_pct"] < plain["moving_soc_pct"] - 5.0
        assert rec["moving_out_kwh"] == pytest.approx(plain["moving_out_kwh"])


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
