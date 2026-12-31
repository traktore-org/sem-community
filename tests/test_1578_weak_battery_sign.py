"""#1578 — a battery at rest says no direction, and the Battery sign row
says the direction SEM reads in.

@bekovan's Huawei pack (2 × 5 kWh) sits at rest each night. Its power
sensor reads +15 W (charging, by Huawei's own sign) while its discharge
counter climbs about 20 W: the pack's own standby use. The sign check
took those weak reads as evidence. Every half hour of the night then said
"contradicts", and after two hours SEM raised the Repair that asks to flip
the battery sign. The user flipped it. From then on SEM read the morning's
1.3 kW solar charge as a discharge.

Then the "Battery sign" row on the System page still said "Normal": it
showed only the learned sign, never the user's flip. So nobody could see
that the flip was on.

A read below ``HeldDirection.STRONG_W`` (100 W) is within a battery's
standby use, so it says nothing about the sign: not to the check, and not
to the learner. A grid meter counts the flow its power sensor shows, so
the grid keeps its weak reads (#1525: a night of 40 W export).
"""
from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from custom_components.solar_energy_management.coordinator import sensor_reader as sr
from custom_components.solar_energy_management.coordinator.publish_diag import (
    build_diagnostics,
)
from custom_components.solar_energy_management.coordinator.sign_audit import (
    HeldDirection,
)
from custom_components.solar_energy_management.tests.sign_homes_1525 import (
    FLIP, Home, bat, grid,
)

FLEET = "__fleet__"
New = sr.SensorReader

#: SEM's battery sign is right (learned or seeded), the grid's too
RIGHT = {"grid_detected": True, "grid_inverted": False,
         "grid_source": "combined:sensor.meter", "battery_basis": "sensor",
         "battery_counters": "own", "battery_detected": {FLEET: True},
         "battery_inverted": {FLEET: False},
         "battery_learned_on": {FLEET: "sensor.a"}}


@pytest.fixture(autouse=True)
def repairs(monkeypatch):
    """The sign Repairs on show, unit → (story, sensor)."""
    shown = {}
    monkeypatch.setattr(sr._ri, "raise_sign_direction",
                        lambda hass, unit, story, *, sensor:
                        shown.__setitem__(unit, (story, sensor)))
    monkeypatch.setattr(sr._ri, "clear_sign_direction",
                        lambda hass, unit: shown.pop(unit, None))
    monkeypatch.setattr(sr._ri, "clear_other_sign_directions",
                        lambda hass, keep: [shown.pop(u) for u in list(shown)
                                            if u not in keep])
    return shown


def _days(home, days, standby_w=20.0, rest_w=15.0, charge_w=1300.0,
          dt=10.0, step=0.01, seen=None, units=(1,)):
    """The reporter's days, from six in the evening: at rest all night,
    the power sensor reading ``rest_w`` of charge while the discharge counter
    climbs ``standby_w``; a solar charge of ``charge_w`` from 09:00 to
    13:00, the standby use still counted as discharge. The house runs on
    the grid. Counters in steps of ``step`` kWh, honest about the flow, one
    pair per battery in ``units``. A second call goes on where the first
    stopped."""
    raw = home.__dict__.setdefault("raw_kwh", {
        **{f"sensor.{side}{n}": 100.0 for n in units for side in ("in", "out")},
        "sensor.imp": 100.0, "sensor.exp": 100.0})
    home.mode = "physics"
    for _ in range(int(days * 86400 / dt)):
        hour = (home.__dict__.get("since_18", 0.0) / 3600 + 18) % 24
        home.since_18 = home.__dict__.get("since_18", 0.0) + dt
        charging = 9 <= hour < 13
        home.b = charge_w if charging else rest_w
        home.g = -300.0 - (charge_w if charging else 0.0) * len(units)
        for n in units:
            raw[f"sensor.in{n}"] += (charge_w if charging else 0.0) * dt / 3.6e6
            raw[f"sensor.out{n}"] += standby_w * dt / 3.6e6
        raw["sensor.imp"] += -home.g * dt / 3.6e6
        for e, kwh in raw.items():
            home.kwh[e] = round(int(kwh / step + 1e-6) * step, 4)
        home.cycle(dt=dt)
        if seen is not None:
            seen.append(dict(repairs_view(home)))


def repairs_view(home):
    return getattr(home.r, "_sign_repairs", None) or {}


def _pack(**kw):
    return Home(New, bat(), grid(), store=dict(RIGHT), **kw)


# ── 1. Nights at rest ask nothing ───────────────────────────────────────────

def test_nights_at_rest_raise_no_sign_repair(repairs):
    """The reporter's case: three days, no Repair at any moment."""
    home = _pack()
    seen = []
    _days(home, 3, seen=seen)
    assert repairs == {}
    assert not any(seen), "never raised, not even for one night"
    assert home.r._battery_sign_inverted[FLEET] is False


def test_a_pack_read_the_wrong_way_still_gets_its_repair(repairs):
    """The check still works: the same pack, its sensor showing the 1.3 kW
    charge as a discharge, is told within the first day."""
    home = _pack(way={"sensor.a": -1})
    _days(home, 1)
    assert repairs == {"battery": (sr._ri.SIGN_LEARNED_UNSURE, "sensor.a")}


@pytest.mark.parametrize("rest_w", [5.0, 15.0, 40.0, 90.0])
def test_any_rest_below_the_strong_line_says_nothing(rest_w, repairs):
    home = _pack()
    _days(home, 2, standby_w=rest_w + 5.0, rest_w=rest_w)
    assert repairs == {}


def test_a_fresh_pack_learns_no_wrong_sign_from_its_nights():
    """The learner reads the same samples. A new pack, nothing learned,
    first sees a night at rest: it must not learn the wrong way round."""
    home = Home(New, bat(), grid(), store={
        "grid_detected": True, "grid_inverted": False,
        "grid_source": "combined:sensor.meter", "battery_basis": "sensor"})
    # 13 hours of rest: from six in the evening to seven in the morning
    _days(home, 13 / 24)
    assert not home.r._battery_sign_detected.get(FLEET), "nothing to learn from"
    _days(home, 2)
    assert home.r._battery_sign_detected[FLEET] is True
    assert home.r._battery_sign_inverted[FLEET] is False


def test_the_strong_line_is_the_battery_floor():
    """One constant: a battery's held direction drops what is below it,
    the grid's keeps a 40 W night (#1525)."""
    battery, grid_held = HeldDirection(HeldDirection.STRONG_W), HeldDirection()
    now = 0.0
    said_b = said_g = 0.0
    for i in range(400):
        # 40 W for 3990 s is 0.044 kWh: it fits a 0.04 kWh step
        deltas = {0: (0.0, 0.01), 399: (0.0, 0.04)}.get(i, (0.0, 0.0))
        said_b = battery.step(deltas, 40.0 if i else -40.0, now)
        said_g = grid_held.step(deltas, 40.0 if i else -40.0, now)
        now += 10.0
    assert said_b == 0.0
    assert said_g == pytest.approx(40.0, abs=1.0)


def test_two_batteries_at_rest_raise_no_repair(repairs):
    """Each battery is checked on its own counters (#647): both at rest."""
    store = {**RIGHT, "battery_detected": {"b1": True, "b2": True},
             "battery_inverted": {"b1": False, "b2": False},
             "battery_learned_on": {"b1": "sensor.a", "b2": "sensor.b"}}
    home = Home(New, bat("sensor.a", n=1), bat("sensor.b", n=2), grid(),
                store=store, way={"sensor.b": 1})
    _days(home, 2, units=(1, 2))
    assert repairs == {}


def _steps(samples, held=None, dt=10.0):
    held, now, out = held or HeldDirection.for_battery(), 0.0, []
    for deltas, watts in samples:
        out.append(held.step(deltas, watts, now))
        now += dt
    return out


def test_a_strong_read_on_a_standby_step_says_nothing():
    """The review's case: half an hour at rest (+15 W), then the standby
    step of the discharge counter lands on a 120 W discharge read. The
    rest is not energy; the step fits nothing."""
    rest = [((0.0, 0.0), 15.0)] * 179
    said = _steps([((0.0, 0.01), 15.0), *rest, ((0.0, 0.01), -120.0)])[-1]
    assert said == 0.0
    # …and on +300 W, the other way, as well
    said = _steps([((0.0, 0.01), 15.0), *rest, ((0.0, 0.01), 300.0)])[-1]
    assert said == 0.0


def test_a_coarse_step_after_a_rest_counts_by_the_strong_energy():
    """1 kWh out at 500 W for two hours, an hour at rest, then the 1 kWh
    discharge counter steps: a discharge, though it steps at rest."""
    out = [((0.0, 0.0), -500.0)] * 720
    rest = [((0.0, 0.0), 15.0)] * 360
    said = _steps([((0.0, 1.0), -500.0), *out, *rest, ((0.0, 1.0), 15.0)])[-1]
    assert said < 0.0


def test_the_reader_gives_batteries_the_floor_and_the_grid_none():
    home = _pack()
    home.cycle(3)
    r = home.r
    assert r._grid_held.weakest_w == 0.0
    assert r._grid_sign_audit.held.weakest_w == 0.0
    assert r._battery_held[FLEET].weakest_w == HeldDirection.STRONG_W
    assert r._battery_audit_for(FLEET).held.weakest_w == HeldDirection.STRONG_W
    assert r._battery_audit_for("b9").held.weakest_w == HeldDirection.STRONG_W


# ── 2. The Battery sign row says the direction SEM reads in ───────────────

def _coord(reader):
    coord = MagicMock()
    coord._sensor_reader = reader
    coord._ev_devices = {}
    coord.config = {}
    coord.update_interval.total_seconds.return_value = 10.0
    coord.trace_health.return_value = {"ok": True}
    coord._get_version.return_value = "x"
    return coord


def test_the_row_says_flipped_while_the_user_flip_is_on():
    home = _pack(b=500.0, g=-300.0)
    home.cycle()
    assert build_diagnostics(_coord(home.r))["diag_battery_sign"] == "normal"
    home.reload(cfg={"battery_sign_user_flip": True})
    p = home.cycle()
    assert p.battery_power == pytest.approx(-500.0), "the flip is applied"
    assert build_diagnostics(_coord(home.r))["diag_battery_sign"] == "negated"
    home.reload(cfg={})
    home.cycle()
    assert build_diagnostics(_coord(home.r))["diag_battery_sign"] == "normal"


def test_a_flip_on_a_negated_lock_reads_normal():
    store = {**RIGHT, "battery_inverted": {FLEET: True}}
    home = Home(New, bat(), grid(), store=store, b=500.0, g=-300.0,
                way={"sensor.a": -1}, cfg={"battery_sign_user_flip": True})
    p = home.cycle()
    assert p.battery_power == pytest.approx(-500.0)
    assert build_diagnostics(_coord(home.r))["diag_battery_sign"] == "normal"


def test_a_named_battery_flip_shows_on_its_own_battery():
    """Two batteries: the flip names one sensor (#1375); only that one
    reads Flipped."""
    store = {**RIGHT, "battery_detected": {"b1": True, "b2": True},
             "battery_inverted": {"b1": False, "b2": False}}
    home = Home(New, bat("sensor.a", n=1), bat("sensor.b", n=2), grid(),
                store=store, b=500.0, g=-300.0, way={"sensor.b": 1},
                cfg={sr.SensorReader.BATTERY_FLIP_SENSORS_KEY: ["sensor.b"]})
    p = home.cycle()
    assert p.batteries["b2"].power_w == pytest.approx(-500.0)
    assert p.batteries["b1"].power_w == pytest.approx(500.0)
    assert build_diagnostics(_coord(home.r))["diag_battery_sign"] == (
        "b1: normal, b2: negated")


def test_a_flip_with_no_sign_learned_reads_flipped_not_learning():
    """Nothing is learned under a flip (#1525): the user's word is final."""
    home = Home(New, bat(), grid(), store={
        "grid_detected": True, "grid_inverted": False,
        "grid_source": "combined:sensor.meter", "battery_basis": "sensor"},
        b=500.0, g=-300.0, cfg={"battery_sign_user_flip": True})
    home.cycle()
    assert build_diagnostics(_coord(home.r))["diag_battery_sign"] == "negated"


def test_the_grid_row_says_the_user_flip_too():
    home = _pack(b=0.0, g=-300.0)
    home.cycle()
    assert build_diagnostics(_coord(home.r))["diag_grid_sign"] == "normal"
    home.reload(cfg=home.r.user_flip_options(FLIP, True))
    p = home.cycle()
    assert p.grid_power == pytest.approx(300.0), "the flip is applied"
    assert build_diagnostics(_coord(home.r))["diag_grid_sign"] == "negated"


def test_a_reader_double_without_a_decision_reads_normal():
    """A test double answers anything: only a real True says negated."""
    reader = MagicMock()
    reader._battery_sign_inverted = {}
    reader._battery_sign_detected = {}
    reader._battery_read_locks = None
    reader._battery_read_flips = None
    reader._battery_read_is_pair = False
    out = build_diagnostics(_coord(reader))
    assert out["diag_grid_sign"] == "normal"
    assert out["diag_battery_sign"] == "learning"


def test_the_flips_the_read_applied_are_kept_beside_its_locks():
    home = _pack(b=500.0, g=-300.0, cfg={"battery_sign_user_flip": True})
    home.cycle()
    assert home.r._battery_read_flips == frozenset({FLEET})
    home.reload(cfg={})
    home.cycle()
    assert home.r._battery_read_flips == frozenset()

