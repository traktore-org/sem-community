"""#1525 / #1520 — whose word sets the direction of a power sensor.

Home Assistant's Energy settings ask which way a battery or grid sensor
counts. SEM follows the answer on a new install, for a sensor picked later
and after the user changes it. "Standard" is the dialog's default, so it is
only where learning starts.

An update never turns a reading over: a home that ran before reads exactly
as the version before read it. That version's sign functions are kept word
for word in ``sign_reader_before_1525`` and run beside today's, both ways
(update and rollback).

The counters never turn a learned sign. What they say over hours is a
Repair. #1520: a learned sign and "Fix battery sign" belong to their sensor.
"""
from __future__ import annotations

import random
from unittest.mock import MagicMock

import pytest

from custom_components.solar_energy_management.coordinator import sensor_reader as sr
from custom_components.solar_energy_management.coordinator.sign_audit import (
    HeldDirection, LastingVerdict,
)
from custom_components.solar_energy_management.ha_energy_reader import (
    _parse_prefs, battery_declared_kind, declared_kind, declared_sign,
    grid_declared_kind,
)
from custom_components.solar_energy_management.tests.sign_homes_1525 import (
    FLIP, HA_WAY, MODES, ROWS, SEM_WAY, SOLAR, Home, bat, grid, home_from,
    old_store, reads, signs,
)
from custom_components.solar_energy_management.tests.sign_reader_before_1525 import (
    ReaderBefore1525,
)

FLEET = "__fleet__"
New = sr.SensorReader
_REAL = {n: getattr(sr._ri, n) for n in (
    "raise_sign_direction", "clear_sign_direction", "clear_other_sign_directions")}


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


def _hours(home, h, **kw):
    """``h`` hours in steps of two minutes."""
    return home.cycle(int(h * 30), dt=120.0, **kw)


def _new(*src, **kw):
    kw = {"b": 1500.0, "g": 1000.0, **kw}
    return Home(New, *src, fresh=True, **kw)


# ── 1. What is declared, and what it means ─────────────────────────────────

@pytest.mark.parametrize("pc,kind,negate,final", [
    ({"stat_rate": "sensor.a"}, "standard", True, False),
    ({"stat_rate_inverted": "sensor.a"}, "inverted", False, True),
    ({"stat_rate_from": "sensor.x", "stat_rate_to": "sensor.y"}, "two_sensors", False, True),
    ({"stat_rate_to_home": "sensor.x"}, "per_direction", True, True),
    ({}, "none", None, False), (None, "none", None, False),
])
def test_the_mapping(pc, kind, negate, final):
    assert declared_kind(pc) == kind
    assert declared_sign(kind) == (negate, final)


def test_the_kind_is_kept_by_the_sensor_sem_reads():
    ed = _parse_prefs(MagicMock(), {"device_consumption": [], "energy_sources": [
        bat("sensor.a", "inverted"), bat("sensor.b", "standard", 2),
        bat("sensor.old", "none", 3), bat("sensor.made", "per_direction", 4),
        grid("sensor.meter", "inverted")]}, quiet=True)
    assert [battery_declared_kind(ed, e) for e in (
        "sensor.a", "sensor.b", "sensor.old", "sensor.made", "sensor.unlisted")] == [
        "inverted", "standard", "none", "per_direction", "none"]
    assert grid_declared_kind(ed, "sensor.meter") == "inverted"
    assert battery_declared_kind(MagicMock(), "sensor.a") == "none"


# ── 2. An update never turns a reading over ────────────────────────────────

@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("row", ROWS)
def test_an_update_reads_as_the_version_before(row, mode):
    """First read and after 50 cycles, also over a restart of the new one."""
    saved = old_store(ReaderBefore1525, row)
    before = reads(ReaderBefore1525, row, saved, mode)
    first, later = reads(New, row, saved, mode)
    assert first == before[0]
    if ROWS[row][3]:
        # Under the user's flip nothing is learned any more: the version
        # before learned a sign there and turned their reading over.
        assert later == first
    else:
        assert later == before[1]
    home = home_from(New, row, saved)
    home.mode = mode
    home.cycle(12)
    kept = signs(home, home.cycle())
    home.reload()
    assert signs(home, home.cycle()) == kept


@pytest.mark.parametrize("row", ROWS)
@pytest.mark.parametrize("fresh", [False, True])
def test_a_rollback_reads_the_same(row, fresh):
    """A store this version wrote, read by the version before it."""
    src, way, brand, flip, learn, _ = ROWS[row]
    if fresh:
        new = Home(New, *src, way=way, brand=brand, b=1500.0, g=1000.0, fresh=True)
        new.cycle(12)
        new.reload(cfg=flip)
    else:
        new = home_from(New, row, old_store(ReaderBefore1525, row))
    new.cycle(12)
    now = signs(new, new.cycle())
    back = home_from(ReaderBefore1525, row, new.save())
    assert signs(back, back.cycle()) == now
    if not flip:
        assert signs(back, back.cycle(20)) == now


def test_a_followed_direction_is_saved_as_a_sign_the_old_version_reads():
    """With counters that never moved: nothing but the saved sign can tell
    the version before."""
    home = _new(bat("sensor.b", "per_direction"), grid(kind="inverted"))
    home.mode = "stuck"
    assert signs(home, home.cycle()) == (1, 1)
    saved = home.save()
    assert saved[0]["battery_detected"] == {FLEET: True}
    back = Home(ReaderBefore1525, *home.src, store=saved[0], basis=saved[1],
                b=1500.0, g=1000.0)
    back.mode = "stuck"
    assert signs(back, back.cycle(3)) == (1, 1)


def test_back_from_an_older_version_is_an_update_again():
    """What the older version learned stays: it dropped the note that SEM
    followed the declaration."""
    new = _new(bat(kind="inverted"), grid(kind="inverted"))
    new.cycle(3)
    old = Home(ReaderBefore1525, *new.src, store=new.save()[0], b=1500.0, g=1000.0,
               way=HA_WAY)
    old.r.reset_sign_state()
    old.r._sign_vote_warmup = 0
    old.cycle(8)
    again = Home(New, *new.src, way=HA_WAY, b=1500.0, g=1000.0,
                 store=old.save()[0], basis=old.save()[1])
    assert signs(again, again.cycle(9)) == (1, 1)


# ── 3. A new install, a new sensor, a changed declaration ──────────────────

@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("w", [1500.0, -1500.0])
def test_a_new_install_follows_a_fixed_direction_from_the_first_read(w, mode):
    for battery in (bat("sensor.a", "inverted"), bat(kind="two"),
                    bat("sensor.b", "per_direction")):
        for meter in (grid(kind="inverted"), grid(kind="two")):
            home = _new(battery, meter, b=w, g=-w, brand="powerwall")
            home.mode = mode
            for n in (1, 1, 30):
                p = home.cycle(n)
                assert (p.battery_power, p.grid_power) == (w, -w)
            home.reload()
            assert home.cycle().battery_power == w


def test_a_new_install_starts_from_standard_and_learns():
    right = _new(bat(), grid(), way=HA_WAY)
    assert signs(right, right.cycle()) == (1, 1)
    other = _new(bat(), grid(), way=SEM_WAY)
    assert signs(other, other.cycle()) == (-1, -1)
    assert signs(other, other.cycle(8)) == (1, 1), "the counters decide"


@pytest.mark.parametrize("brand,way", [("fronius", -1), ("solaredge", -1),
                                       ("huawei_solar", 1), ("goodwe", 1)])
def test_a_known_brand_named_only_in_the_energy_settings(brand, way):
    home = _new(grid(), way={"sensor.meter": way}, brand=brand)
    home.mode = "stuck"
    assert [home.cycle().grid_power for _ in range(3)] == [1000.0] * 3


@pytest.mark.parametrize("reload", [True, False])
@pytest.mark.parametrize("updated", [True, False])
def test_a_sensor_picked_later_follows_its_declaration(updated, reload):
    if updated:
        home = home_from(New, "standard, learned negate",
                         old_store(ReaderBefore1525, "standard, learned negate"))
    else:
        home = _new(bat(), grid(), way=HA_WAY)
    home.way.update({"sensor.c": 1, "sensor.meter3": 1})
    home.cycle(8)
    pick = bat("sensor.c", "inverted"), grid("sensor.meter3", "inverted")
    home.reload(*pick) if reload else home.settings(*pick)
    home.mode = "missing"
    p = home.cycle()
    assert (p.battery_power, p.grid_power) == (1500.0, 1000.0)


@pytest.mark.parametrize("reload", [True, False])
def test_a_changed_declaration_wins_at_once(reload):
    """An updated home that read right against a wrong "Inverted"; the user
    corrects it, then changes it back. Each is their act."""
    row = "inverted wrong, learned"
    home = home_from(New, row, old_store(ReaderBefore1525, row))
    assert signs(home, home.cycle(5)) == (1, 1)
    for kind, reading in (("standard", 1), ("inverted", -1), ("standard", 1)):
        new = bat(kind=kind), grid(kind=kind)
        home.reload(*new) if reload else home.settings(*new)
        assert signs(home, home.cycle()) == (reading, reading)
    assert signs(home, home.cycle(9)) == (1, 1)


def test_an_entry_saved_again_as_standard_is_no_change():
    """An entry from before the dialog asked gets "Standard" written when it
    is saved for another reason. An unlearned home reads on as it did."""
    row = "no direction asked, unlearned"
    home = home_from(New, row, old_store(ReaderBefore1525, row))
    home.mode = "stuck"
    home.cycle(2)
    home.reload(bat(), grid())
    assert signs(home, home.cycle(3)) == (1, 1)


def test_a_reset_learns_from_the_counters_not_the_settings():
    home = _new(bat(kind="inverted"), grid(kind="inverted"), way=HA_WAY)
    assert signs(home, home.cycle(9)) == (-1, -1), "the settings are wrong"
    home.r.reset_sign_state()
    home.r._sign_vote_warmup = 0
    assert signs(home, home.cycle(9)) == (1, 1)


# ── 4. #1520: a sign and a flip belong to their sensor ─────────────────────

@pytest.mark.parametrize("reload", [True, False])
def test_six_swaps_and_each_sensor_reads_right(reload, repairs):
    home = _new(bat("sensor.a"), grid("sensor.meter"), way={"sensor.meter2": -1})
    home.cycle(9)
    for i in range(6):
        src = (bat("sensor.a"), grid("sensor.meter")) if i % 2 else (
            bat("sensor.b"), grid("sensor.meter2"))
        home.reload(*src) if reload else home.settings(*src)
        assert signs(home, home.cycle(9)) == (1, 1)
    assert repairs == {}


def test_a_flip_is_not_carried_to_another_sensor():
    """The path of #1520: "Fix battery sign" was on, so the old sign and the
    flip both went to the next sensor."""
    home = _new(bat("sensor.a", "inverted"), cfg={"battery_sign_user_flip": True})
    home.cycle(3)
    home.reload(bat("sensor.b"))
    assert home.cycle().battery_power == 1500.0
    assert home.r.legacy_flip_cleared is True, "the option is turned off"
    assert home.r.battery_sign_from() != "turned"


def test_a_sum_belongs_to_its_meters_and_keeps_the_old_name():
    home = _new(grid(), grid("sensor.meter2", n="2"),
                way={"sensor.meter3": -1, "sensor.meter4": -1})
    assert home.cycle(9).grid_power == 2000.0
    assert home.save()[0]["grid_source"] == "sum:2", "an older version reads it"
    home.reload(grid("sensor.meter2", n="2"), grid())           # another order
    assert home.cycle().grid_power == 2000.0 and home.r._grid_sign_detected
    home.reload(grid("sensor.meter3"), grid("sensor.meter4", n="2"))
    home.cycle()
    assert home.r._grid_sign_detected is False, "as many, but others"
    assert home.cycle(9).grid_power == 2000.0


def test_a_flip_on_a_sum_is_about_its_meters():
    cfg = {"grid_sign_user_flip": True, "grid_sign_user_flip_source": "sum:2"}
    home = _new(grid(), grid("sensor.meter2", n="2"), cfg=cfg)
    home.cycle()
    assert home.r.grid_sign_from() == "turned"
    home.way.update({"sensor.meter3": 1, "sensor.meter4": 1})
    home.reload(grid("sensor.meter3"), grid("sensor.meter4", n="2"))
    home.cycle()
    assert home.r.grid_sign_from() != "turned"


# ── 5. The counters say it; they turn nothing ──────────────────────────────

RIGHT = {"grid_detected": True, "grid_inverted": False,
         "grid_source": "combined:sensor.meter", "battery_basis": "sensor",
         "battery_counters": "own"}


def _night(seed, trickle, spike, every, step, mirror=1, nights=3, dur=1):
    """Ten hours a night of a weak flow one way, with short strong flows the
    other way when a load switches on. The counters are honest, in steps."""
    rnd = random.Random(seed)
    home = Home(New, grid(), store=dict(RIGHT), g=1.0, warm=30)
    home.mode = "physics"
    raw = {"exp": 100.0, "imp": 100.0}
    wrong = k = 0
    for i in range(nights * 3600):
        if i % 3600 < 60:
            g = -900 + rnd.uniform(-50, 50)             # the evening
        else:
            k = k - 1 if k > 0 else dur if rnd.random() < 1 / every else 0
            g = -spike * rnd.uniform(0.6, 1.4) if k > 0 else trickle + rnd.uniform(-20, 20)
        home.g = g = g * mirror
        raw["exp" if g > 0 else "imp"] += abs(g) * 10 / 3.6e6
        for side, kwh in raw.items():
            home.kwh["sensor." + side] = round(int(kwh / step + 1e-6) * step, 4)
        wrong += home.cycle().grid_power * g < 0
    return wrong


@pytest.mark.parametrize("mirror", [1, -1])
@pytest.mark.parametrize("args", [(40, 800, 60, 0.01), (60, 1500, 30, 0.01),
                                  (60, 1500, 60, 0.001)])
def test_nights_of_weak_export_and_short_imports_turn_nothing(args, mirror, repairs):
    for seed in range(3):
        assert _night(seed, *args, mirror=mirror) == 0
        assert repairs == {}


@pytest.mark.parametrize("seed", range(3))
def test_the_same_nights_teach_no_wrong_sign(seed):
    """With nothing learned yet, the vote must not take those samples."""
    rnd = random.Random(seed)
    home = Home(New, grid(), store={"battery_basis": "sensor"}, g=1.0)
    home.mode = "physics"
    raw = {"exp": 100.0, "imp": 100.0}
    for _ in range(3600):
        home.g = g = -800.0 if rnd.random() < 1 / 60 else 40.0
        raw["exp" if g > 0 else "imp"] += abs(g) * 10 / 3.6e6
        for side, kwh in raw.items():
            home.kwh["sensor." + side] = round(int(kwh * 100 + 1e-6) / 100, 2)
        home.cycle()
    assert home.r._grid_sign_inverted is False


def test_swapped_counters_with_solar_turn_nothing_and_the_repair_stays(repairs):
    """The reviewer's four days: the sign learned from solar is right, the
    two kWh counters are swapped in the Energy settings."""
    home = Home(New, grid(), SOLAR, store=dict(RIGHT), solar=0.0, g=-800.0)
    home.mode = "disagree"
    seen = []
    for i in range(4 * 300):
        by_day = 100 <= i % 300 < 200
        home.solar = (3000.0 if i % 4 < 2 else 500.0) if by_day else 0.0
        home.g = home.solar - 300 if by_day else -800.0
        assert home.cycle(dt=288.0).grid_power * home.g > 0
        seen.append("grid" in repairs)
    assert repairs == {"grid": (sr._ri.SIGN_LEARNED_UNSURE, "sensor.meter")}
    assert seen == sorted(seen), "raised once, never gone in between"


@pytest.mark.parametrize("hours,raised", [(1, False), (4, True)])
def test_a_repair_needs_hours_and_goes_after_hours(hours, raised, repairs):
    home = _new(bat(kind="inverted"), grid(kind="inverted"))
    home.mode = "disagree"
    _hours(home, hours)
    want = {"battery": (sr._ri.SIGN_DECLARED_DISAGREES, "sensor.a"),
            "grid": (sr._ri.SIGN_DECLARED_DISAGREES, "sensor.meter")}
    assert repairs == (want if raised else {})
    if not raised:
        return
    assert signs(home, home.cycle()) == (1, 1), "nothing is turned"
    home.reload()
    repairs["battery_b9"] = ("left by a run before", "sensor.x")
    home.cycle()
    assert repairs == want, "said again at once, and what is not ours is gone"
    home.mode = "agree"
    _hours(home, 1)
    assert repairs == want
    _hours(home, 4)
    assert repairs == {}


@pytest.mark.parametrize("row,story", [
    ("inverted wrong, learned", sr._ri.SIGN_COUNTERS_WIN),
    ("inverted right, learned", None),
    ("per direction, unlearned", None),
])
def test_an_updated_home_hears_that_its_settings_are_wrong(row, story, repairs):
    home = home_from(New, row, old_store(ReaderBefore1525, row))
    _hours(home, 4)
    assert signs(home, home.cycle())[0] == 1
    assert {v[0] for v in repairs.values()} == ({story} if story else set())


def test_a_battery_per_direction_hears_that_two_sensors_are_swapped(repairs):
    home = _new(bat("sensor.a", "per_direction"))       # counts the wrong way
    _hours(home, 4)
    assert repairs == {"battery": (sr._ri.SIGN_SENSORS_SWAPPED, "sensor.a")}


def test_the_user_flip_is_the_last_word(repairs):
    for kind in ("inverted", "standard"):
        repairs.clear()
        home = _new(bat(kind=kind), grid(kind=kind))
        home.cycle(9)
        home.reload(cfg=home.r.user_flip_options(FLIP, True))
        for mode in ("agree", "disagree"):
            home.mode = mode
            for _ in range(5):
                assert signs(home, _hours(home, 1)) == (-1, -1)
        assert home.r.battery_sign_from() == home.r.grid_sign_from() == "turned"
        assert {v[0] for v in repairs.values()} == (
            {sr._ri.SIGN_DECLARED_TURNED} if kind == "inverted" else set())
        home.reload(cfg={})
        assert signs(home, home.cycle()) == (1, 1) and repairs == {}


def test_a_step_counts_only_when_the_power_held_its_direction():
    held = HeldDirection()
    assert held.step((0.0, 0.01), 900) is True, "one way since SEM started"
    assert held.step((0.0, 0.0), 900) is True
    assert held.step((0.0, 0.0), 40) is False
    assert held.step((0.0, 0.01), 900) is False, "weak power in between"
    assert held.step((0.0, 0.01), 900) is True
    held.step((0.0, 0.0), -900)
    assert held.step((0.0, 0.01), 900) is False, "it ran the other way in between"
    assert held.step(None, 900) is False
    assert held.step((0.01, 0.0), 900) is False, "a reset: nothing is known"


def test_the_verdict_takes_hours_both_ways():
    v = LastingVerdict()

    def half_hours(n, against):
        for _ in range(n):
            v.add(half_hours.t, against, 500.0)
            half_hours.t += 1800.0
    half_hours.t = 0.0
    half_hours(4, True)
    assert v.verdict is None                # the fourth is not over yet
    half_hours(1, True)
    assert v.verdict == "contradicts"
    half_hours(4, False)
    assert v.verdict == "contradicts"
    half_hours(1, False)
    assert v.verdict == "agrees"


# ── 6. Said in plain words ─────────────────────────────────────────────────

def test_the_diagnostics_say_where_the_sign_comes_from():
    said = {}
    for kind, cfg in (("inverted", {}), ("standard", {}), ("standard", FLIP)):
        home = _new(bat(kind=kind), cfg=cfg)
        home.cycle(9)
        d = home.r.battery_sign_diagnostics()
        said[d["sign_from"]] = d["sign_from_words"]
    assert said == {"declared": "declared in Home Assistant",
                    "learned": "learned from the kWh counters",
                    "turned": "turned by you"}
    assert New.SIGN_FROM_WORDS["no_counters"] == "no counters to learn from"


async def test_the_real_repair_texts_take_the_sensor(hass):
    from homeassistant.helpers import issue_registry as ir

    from custom_components.solar_energy_management.const import DOMAIN
    say, clear, clear_others = _REAL.values()
    say(hass, "grid", sr._ri.SIGN_SENSORS_SWAPPED, sensor="sensor.x")
    say(hass, "battery", sr._ri.SIGN_COUNTERS_WIN, sensor="sensor.y")

    def issue(unit):
        return ir.async_get(hass).async_get_issue(DOMAIN, f"sign_direction_{unit}")
    assert issue("grid").translation_key == "sign_sensors_swapped"
    assert issue("grid").translation_placeholders == {"sensor": "sensor.x"}
    clear_others(hass, {"grid"})
    assert issue("battery") is None and issue("grid")
    clear(hass, "grid")
    assert issue("grid") is None
