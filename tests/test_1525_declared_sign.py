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
    FLIP, HA_WAY, LIVES, MODES, ROWS, SEM_WAY, SOLAR, Home, bat, grid, home_from,
    live, old_store, reads, signs,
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
    home.registry = {"sensor.c": ("sensor", "inv", "c"), "sensor.meter3": ("sensor", "inv", "m")}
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


# ── 4b. Renamed entities ───────────────────────────────────────────────────

def _registered(home):
    home.registry = {"sensor.a": ("sensor", "inv", "bat"),
                     "sensor.meter": ("sensor", "inv", "grid")}


def _rename(home, old, new):
    home.registry[new] = home.registry.pop(old)
    home.way[new] = home.way.pop(old)


def _renamed(home, case):
    """The user's act in the registry; returns what they then pick."""
    a, m = home.way["sensor.a"], home.way["sensor.meter"]
    if case == "rename":
        _rename(home, "sensor.a", "sensor.a2")
        _rename(home, "sensor.meter", "sensor.meter9")
        return "sensor.a2", "sensor.meter9"
    if case.startswith("new sensor on the old id"):
        _rename(home, "sensor.a", "sensor.a_old")
        _rename(home, "sensor.meter", "sensor.meter_old")
        home.registry.update({"sensor.a": ("sensor", "inv", "bat2"),
                              "sensor.meter": ("sensor", "inv", "grid2")})
        home.way.update({"sensor.a": -a, "sensor.meter": -m})
        return (("sensor.a", "sensor.meter") if case.endswith("kept")
                else ("sensor.a_old", "sensor.meter_old"))
    # swap: the names a and x change places
    home.registry.update({"sensor.a": ("sensor", "inv", "x"),
                          "sensor.meter": ("sensor", "inv", "y"),
                          "sensor.x": ("sensor", "inv", "bat"),
                          "sensor.meterx": ("sensor", "inv", "grid")})
    home.way.update({"sensor.a": -a, "sensor.meter": -m,
                     "sensor.x": a, "sensor.meterx": m})
    return "sensor.x", "sensor.meterx"


#: how a home came to its sign: declared kind, the sensors' way, how the
#: counters ran while it learned, the flip, a new install?
IDENTITIES = {
    "flipped": ("standard", SEM_WAY, "disagree", True, False),
    "flipped, unlearned": ("standard", HA_WAY, "stuck", True, False),
    "locked right": ("standard", HA_WAY, "agree", False, False),
    "locked right, as-is": ("standard", SEM_WAY, "agree", False, False),
    "wrong declaration, learned": ("inverted", HA_WAY, "agree", False, False),
    "wrong declaration, followed": ("inverted", HA_WAY, "agree", False, True),
    "unlearned": ("standard", SEM_WAY, "stuck", False, False),
}
CASES = ("rename", "new sensor on the old id, kept",
         "new sensor on the old id, old one picked", "swap")


def _delete_the_old(home):
    """The registry entries and states of the sensors now called ``_old``."""
    for e in ("sensor.a_old", "sensor.meter_old"):
        home.registry.pop(e, None)
        home.way.pop(e, None)


def _after_a_rename(reader, identity, case, before, after, deleted=None):
    """The signs at the end, honest counters from the rename on. And the
    readings of every start, for a flip that comes back later."""
    kind, way, learn, flip, fresh = IDENTITIES[identity]
    home = Home(reader, bat(kind=kind), grid(kind=kind), way=way, b=1500.0,
                g=1000.0, fresh=fresh and reader is New)
    _registered(home)
    home.mode = learn
    home.cycle(12)
    home.reload(cfg=FLIP if flip else {})
    home.cycle(3)
    home.mode = "agree"
    picks = _renamed(home, case)

    def restart(*src):
        # the coordinator turned a flip off that says nothing any more
        cfg = {**home.cfg, "battery_sign_user_flip": False
               } if home.r.legacy_flip_cleared else None
        home.reload(*src, cfg=cfg)
    for _ in range(before):
        home.cycle(12)
        restart()
    home.cycle(12)
    restart(bat(picks[0], kind), grid(picks[1], kind))
    ends = [signs(home, home.cycle(12))]
    for n in range(after):
        if n == deleted:
            _delete_the_old(home)
            ends.append(signs(home, home.cycle(12)))
        restart()
        ends.append(signs(home, home.cycle(12)))
    return ends


@pytest.mark.parametrize("before", range(4))
@pytest.mark.parametrize("case", CASES)
@pytest.mark.parametrize("identity", IDENTITIES)
def test_a_rename_never_reads_worse_than_the_version_before(identity, case, before):
    """Battery and grid, on every start: right wherever it was right."""
    old = _after_a_rename(ReaderBefore1525, identity, case, before, 3)
    new = _after_a_rename(New, identity, case, before, 3)
    for start, (was, now) in enumerate(zip(old, new, strict=True)):
        for unit, o, n in zip(("battery", "grid"), was, now, strict=True):
            assert n == 1 or o != 1, f"{unit}, start {start}: was right"


@pytest.mark.parametrize("deleted", range(4))
@pytest.mark.parametrize("identity", IDENTITIES)
def test_nor_when_the_old_entry_is_deleted_later(identity, deleted):
    """``deleted`` restarts after the new sensor took the name. What was told
    then stays: the flip does not come back on the new sensor."""
    args = identity, "new sensor on the old id, kept", 0, deleted + 3, deleted
    old = _after_a_rename(ReaderBefore1525, *args)
    new = _after_a_rename(New, *args)
    for start, (was, now) in enumerate(zip(old, new, strict=True)):
        for unit, o, n in zip(("battery", "grid"), was, now, strict=True):
            assert n == 1 or o != 1, f"{unit}, step {start}: was right"


def test_only_the_user_sets_a_spent_flip_again():
    home = _new(bat("sensor.a"), bat("sensor.b", n=2), grid())
    home.registry = {"sensor.a": ("sensor", "inv", "1"), "sensor.b": ("sensor", "inv", "2"),
                     "sensor.meter": ("sensor", "inv", "3")}
    home.cycle(9)
    cfg = {"battery_sign_user_flip_sensors": ["sensor.b"], "grid_sign_user_flip": True,
           "grid_sign_user_flip_source": "combined:sensor.meter"}
    home.reload(cfg=cfg)
    assert signs(home, home.cycle()) == (1, -1, -1)
    for e, uid in (("sensor.b", "4"), ("sensor.meter", "5")):
        _rename(home, e, f"{e}_old")
        home.registry[e], home.way[e] = ("sensor", "inv", uid), 1
    home.reload()
    assert signs(home, home.cycle(9)) == (1, 1, 1)
    for e in ("sensor.b_old", "sensor.meter_old"):
        del home.registry[e], home.way[e]
    home.reload()
    assert signs(home, home.cycle(9)) == (1, 1, 1)
    assert home.r.user_flip_on_for_tap() is False, "a tap turns it on"
    home.r.forget_flip("battery:sensor.b")
    home.reload(cfg={**cfg, **home.r.user_flip_options(cfg, True)})
    for _ in range(2):
        assert signs(home, home.cycle(3)) == (1, -1, -1)
        home.reload()


@pytest.mark.parametrize("fresh", [True, False])
def test_a_sensor_without_a_registry_entry(fresh):
    """Renamed or new: nobody can tell. An updated home learns it, as the
    version before did; a new install follows what was declared for it."""
    row = "inverted wrong, learned"
    home = (_new(*ROWS[row][0], way=HA_WAY) if fresh
            else home_from(New, row, old_store(ReaderBefore1525, row)))
    home.cycle(3)
    home.way.update({"sensor.c": -1, "sensor.meter3": -1})
    for _ in range(3):
        home.reload(bat("sensor.c", "inverted"), grid("sensor.meter3", "inverted"))
        end = signs(home, home.cycle(9))
    assert end == ((-1, -1) if fresh else (1, 1))


def test_an_id_with_no_sensor_behind_it_is_not_a_new_pick():
    """The Energy settings still name the old id: nothing is noted, locked or
    declared for it, and the sensor that then appears is judged fresh."""
    home = _new(bat("sensor.gone", "inverted"), grid("sensor.no_meter", "inverted"))
    home.cycle(5)
    assert home.r._declared == {} and home.r._battery_sign_detected.get(FLEET) is not True
    home.way.update({"sensor.gone": 1, "sensor.no_meter": 1})
    p = home.cycle()
    assert (p.battery_power, p.grid_power) == (1500.0, 1000.0)
    assert home.r.battery_sign_from() == "declared"


def test_a_device_replaced_under_its_name_reads_as_before():
    """The old registry entry is gone: nobody can tell, so the learned sign
    stays, as in the version before."""
    home = _new(bat(), grid(), way=HA_WAY)
    _registered(home)
    home.cycle(9)
    home.registry = {"sensor.a": ("sensor", "inv", "new"),
                     "sensor.meter": ("sensor", "inv", "new2")}
    home.mode = "stuck"
    home.reload()
    assert signs(home, home.cycle()) == (1, 1)
    assert home.r._battery_sign_detected[FLEET] and home.r._grid_sign_detected


def test_a_named_battery_flip_stays_with_its_sensor():
    home = _new(bat("sensor.a"), bat("sensor.b", n=2))
    home.registry = {"sensor.a": ("sensor", "inv", "1"), "sensor.b": ("sensor", "inv", "2")}
    home.cycle(9)
    home.reload(cfg={"battery_sign_user_flip_sensors": ["sensor.b"]})
    assert signs(home, home.cycle())[:2] == (1, -1)
    _rename(home, "sensor.b", "sensor.b_old")
    home.registry["sensor.b"], home.way["sensor.b"] = ("sensor", "inv", "3"), 1
    for _ in range(4):
        assert signs(home, home.cycle(9))[:2] == (1, 1)
        home.reload()


def test_the_registry_id_is_read_from_home_assistant(hass):
    from homeassistant.helpers import entity_registry as er
    reg = er.async_get(hass)
    entry = reg.async_get_or_create("sensor", "inv", "u1", suggested_object_id="power")
    reader = New(hass, {})
    saved = reader._registry_id(entry.entity_id)
    assert saved == ("sensor", "inv", "u1")
    reg.async_update_entity(entry.entity_id, new_entity_id="sensor.renamed")
    assert reader._entity_with_id(saved) == "sensor.renamed"
    assert reader._registry_id(entry.entity_id) is None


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
    assert repairs == {}, "what is not ours is gone; ours waits for fresh readings"
    home.cycle(4)
    assert repairs == want
    home.mode = "agree"
    _hours(home, 1)
    assert repairs == want
    _hours(home, 4)
    assert repairs == {}


def _wrong_counters():
    return Home(New, bat(), grid(), b=1500.0, g=1000.0, store={
        **RIGHT, "battery_detected": {FLEET: True}, "battery_inverted": {FLEET: False},
        "battery_learned_on": {FLEET: "sensor.a"}})


def test_a_repair_comes_and_goes_with_a_restart_every_hour(repairs):
    home = _wrong_counters()
    for mode, units in (("disagree", {"battery", "grid"}), ("agree", set())):
        home.mode = mode
        for _ in range(4):
            _hours(home, 1)
            home.reload()
        home.cycle(5)
        assert set(repairs) == units


@pytest.mark.parametrize("minutes", [60, 100, 118, 122, 240])
@pytest.mark.parametrize("restart", [True, False])
def test_no_repair_is_raised_after_its_cause_is_gone(minutes, restart, repairs):
    home = _wrong_counters()
    home.mode = "disagree"
    home.cycle(minutes, dt=60.0)
    shown = dict(repairs)
    home.mode = "agree"
    if restart:
        home.reload()
    for _ in range(300):
        home.cycle(dt=60.0)
        assert not repairs or (shown and not restart)
    assert repairs == {}


def test_a_damaged_record_of_the_evidence_is_a_fresh_one():
    for saved in (None, [], ["agrees"], ["x", None, 1, 1, 0.0, 0.0], [None, None, "a", 1, 0, 0]):
        assert LastingVerdict.load(saved).save() == LastingVerdict().save()
    good = ["agrees", "contradicts", 3, 77, 1.0, 2.0]
    assert LastingVerdict.load(good).save() == good
    old = LastingVerdict.load(["contradicts", "contradicts", 5, 0, 0.0, 9.0])
    assert old.said is None
    for _ in range(3):
        old.add(100.0, True, 5.0)
    assert old.said == "contradicts"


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
    # (#1593) These homes are new: under a flip nothing is learned, and a
    # sign that was never learned is not checked, so no counters' answer
    # comes. A flip on a LEARNED sign is told when the counters disagree
    # (tests/test_1593_flipped_sign_is_told.py); the sign stays as flipped.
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


def _track(samples, dt=10.0):
    """What the samples ``(deltas, watts)`` stand for, each ``dt`` apart."""
    held, now, out = HeldDirection(), 0.0, []
    for deltas, watts in samples:
        out.append(held.step(deltas, watts, now))
        now += dt
    return out


def test_a_step_held_strong_and_one_way_counts():
    up = (0.0, 0.01)
    assert _track([(up, 900), ((0.0, 0.0), 900), (up, 900)]) == [900, 0.0, 900]


def test_a_step_with_a_weak_moment_counts_by_its_energy():
    """1 kWh at 1000 W with ten weak seconds: the old "every cycle" rule
    lost the hour. A step too small or too big for the energy says nothing."""
    hour = [((0.0, 0.0), 1000)] * 180 + [((0.0, 0.0), 40)] + [((0.0, 0.0), 1000)] * 178
    for size, counts in ((1.0, True), (0.3, False), (4.0, False)):
        last = _track([((0.0, 1.0), 1000), *hour, ((0.0, size), 1000)])[-1]
        assert (950 < last < 1000) if counts else last == 0.0


def test_a_step_that_holds_the_other_way_says_nothing_wrong():
    """A night of 40 W one way, then 10 s of 3 kW the other way ends the
    small counter's step: the night's energy does not fit it."""
    weak = [((0.0, 0.0), 40)] * 2000
    assert _track([((0.0, 0.01), -3000), *weak, ((0.0, 0.01), -3000)])[-1] == 0.0


def test_two_ways_nearly_even_count_when_only_one_is_the_step():
    into, out = [((0.0, 0.0), 500)] * 720, [((0.0, 0.0), -500)] * 400
    assert _track([((1.0, 0.0), 500), *into, *out, ((1.0, 0.0), 500)])[-1] > 0
    even = [((0.0, 0.0), -500)] * 720
    assert _track([((1.0, 0.0), 500), *into, *even, ((1.0, 0.0), 40)])[-1] == 0.0


def test_a_reset_a_gap_or_two_steps_at_once_say_nothing():
    up = (0.0, 0.01)
    assert _track([(up, 900), (None, 900), (up, 900)])[1:] == [0.0, 0.0]
    assert _track([(up, 900), (up, 900)], dt=3600.0)[1] == 0.0
    assert _track([((0.01, 0.01), 900)]) == [0.0]


@pytest.mark.parametrize("scale", [1.0, 0.9, 1.1])
@pytest.mark.parametrize("name", LIVES)
def test_real_homes_learn_right_and_about_as_fast_as_before(name, scale):
    """The vote's own rule on three days of each home, the power meter right
    or 10 % off: never a wrong sign, and within 1.6 times the hours the
    version before needed (it locked three of these homes wrong)."""
    # (#1578) the battery's own: a step below 100 W says nothing
    held = {"grid": HeldDirection(), "battery": HeldDirection.for_battery()}
    votes = {k: [0.0, 0.0, 0] for k in held}
    learned, last = {}, None
    for now, bat_w, grid_w, kwh in live(name):
        if now >= 300:
            for unit, watts, one, two in (("grid", grid_w, "exp", "imp"),
                                          ("battery", bat_w, "in", "out")):
                deltas = kwh[one] - last[one], kwh[two] - last[two]
                said = held[unit].step(deltas, watts * scale, now)
                if said and unit not in learned:
                    v = votes[unit]
                    v[0] += abs(said) if (said > 0) == (deltas[0] > 0.001) else -abs(said)
                    v[1] += abs(said)
                    v[2] += 1
                    if v[2] >= 3 and abs(v[0]) / v[1] >= 0.75:
                        assert v[0] > 0, f"{unit} learned the wrong way round"
                        learned[unit] = now / 3600
        last = dict(kwh)
        if len(learned) == 2:
            break
    for unit, before in zip(("grid", "battery"), LIVES[name][-2:], strict=True):
        if before is not None:
            slowest = 1.85 if scale != 1.0 else 1.61
            assert learned[unit] <= max(before * slowest, before + 0.5)


@pytest.mark.parametrize("name", ["10 Wh steps", "small battery, 0.1 kWh"])
def test_a_real_home_through_the_reader(name):
    home = Home(New, bat(), grid(), way=HA_WAY, store={"battery_basis": "sensor"}, warm=30)
    home.mode = "live"
    for _now, home.b, home.g, kwh in live(name, days=0.15):
        home.kwh.update({"sensor.in1": kwh["in"], "sensor.out1": kwh["out"],
                         "sensor.imp": kwh["imp"], "sensor.exp": kwh["exp"]})
        home.cycle()
    assert home.r._grid_sign_detected and home.r._grid_sign_inverted
    assert home.r._battery_sign_detected[FLEET] and home.r._battery_sign_inverted[FLEET]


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
