"""#1525 / #1520 — whose word sets the direction of a power sensor.

Home Assistant's Energy settings ask which way a battery or grid power sensor
counts. SEM dropped the answer and learned the direction from the kWh
counters, and could turn what the user had set. Now "Inverted", two sensors
and per direction are final; "Standard" is the dialog's default, so it is
only where learning starts.

#1520: a learned sign was kept when another sensor was picked, and the check
that saw the counters disagree only wrote a log line. Now a sign (and "Fix
battery sign") belongs to its sensor, and the check drops a contradicted
learned sign once; a second time within a day it raises a Repair.

Everything runs through the real parser and the real ``read_power``.
"""
from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from custom_components.solar_energy_management.coordinator import sensor_reader as sr
from custom_components.solar_energy_management.ha_energy_reader import (
    _parse_prefs, battery_declared_kind, declared_kind, declared_sign,
    grid_declared_kind,
)

FLEET = "__fleet__"
REPAIR = {"declared": sr._ri.SIGN_DECLARED_DISAGREES,
          "turned": sr._ri.SIGN_DECLARED_TURNED,
          "unsure": sr._ri.SIGN_LEARNED_UNSURE}


def _pc(kind, sensor):
    return {"standard": {"stat_rate": sensor},
            "inverted": {"stat_rate_inverted": sensor}}[kind]


def _battery(sensor="sensor.a", kind="standard", n=1, power_config=True):
    src = {"type": "battery", "stat_energy_from": f"sensor.out{n}",
           "stat_energy_to": f"sensor.in{n}",
           "stat_rate": sensor + ("_inverted" if kind == "inverted" else "")}
    if power_config:
        src["power_config"] = _pc(kind, sensor)
    return src


def _grid(sensor="sensor.meter", kind="standard"):
    return {"type": "grid", "stat_energy_from": "sensor.imp",
            "stat_energy_to": "sensor.exp", "power_config": _pc(kind, sensor)}


class Home:
    """One house. ``battery_w`` and ``grid_w`` are the truth in SEM's sign;
    ``way`` says how each sensor shows it (+1 SEM's sign, -1 the opposite)."""

    def __init__(self, *sources, way=None, config=None, store=None, brand=None,
                 battery_w=0.0, grid_w=0.0):
        self.battery_w, self.grid_w = battery_w, grid_w
        self.way = {"sensor.a": 1, "sensor.b": -1, "sensor.meter": 1,
                    "sensor.meter2": -1, **(way or {})}
        self.kwh = dict.fromkeys(("sensor.in1", "sensor.out1", "sensor.in2",
                                  "sensor.out2", "sensor.imp", "sensor.exp"), 100.0)
        self.swap = False                   # the two battery counters lie
        self.now = 1_000_000.0
        self.repairs = {}
        self.config, self.brand = dict(config or {}), brand
        self.start(*sources, store=store)

    def start(self, *sources, store=None, config=None):
        """A start of SEM (the first, or after a reload)."""
        if config is not None:
            self.config = dict(config)
        hass = MagicMock()
        hass.states.get = self._get
        hass.states.async_all = MagicMock(return_value=[])
        self.reader = sr.SensorReader(hass, dict(self.config))
        # an owner no brand table knows, unless a brand is given
        self.reader._entity_owner = lambda e: (self.brand or "template", None)
        self.reader._now_wall = lambda: self.now
        if store is not None:
            self.reader.restore_sign_state(store)
        self.reader._sign_vote_warmup = 0
        self.settings(*sources)

    def settings(self, *sources):
        self.ed = _parse_prefs(MagicMock(), {
            "energy_sources": list(sources), "device_consumption": []}, quiet=True)
        self.reader.set_energy_dashboard_config(self.ed)

    def reload(self, *sources, config=None):
        self.start(*sources, store=self.reader.export_sign_state(), config=config)

    def _get(self, eid):
        def state(v, unit):
            return MagicMock(state=str(v), attributes={"unit_of_measurement": unit})
        if eid in self.kwh:
            return state(self.kwh[eid], "kWh")
        if eid in self.way:
            truth = self.grid_w if "meter" in eid else self.battery_w
            return state(truth * self.way[eid], "W")
        extra = {"sensor.dis": max(0, -self.battery_w), "sensor.chg": max(0, self.battery_w),
                 "sensor.g_in": max(0, -self.grid_w), "sensor.g_out": max(0, self.grid_w)}
        return state(extra[eid], "W") if eid in extra else None

    def cycle(self, n=1):
        p = None
        for _ in range(n):
            p = self.reader.read_power()
            if self.battery_w:
                side = (self.battery_w > 0) != self.swap
                for k in "12":
                    self.kwh[("sensor.in" if side else "sensor.out") + k] += 0.1
            if self.grid_w:
                side = (self.grid_w > 0) != self.swap
                self.kwh["sensor.exp" if side else "sensor.imp"] += 0.1
        return p

    def lock(self, bid=FLEET):
        r = self.reader
        return r._battery_sign_inverted[bid] if r._battery_sign_detected.get(bid) else None


@pytest.fixture(autouse=True)
def repairs(monkeypatch):
    """The sign Repairs on show, unit → (story, sensor, counter)."""
    shown = {}
    monkeypatch.setattr(sr._ri, "raise_sign_direction",
                        lambda hass, unit, story, *, sensor, counter=None:
                        shown.__setitem__(unit, (story, sensor, counter)))
    monkeypatch.setattr(sr._ri, "clear_sign_direction",
                        lambda hass, unit: shown.pop(unit, None))
    monkeypatch.setattr(sr._ri, "clear_other_sign_directions",
                        lambda hass, keep: [shown.pop(u) for u in list(shown)
                                            if u not in keep])
    return shown


# ── 1. The mapping ─────────────────────────────────────────────────────────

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
        _battery("sensor.a", "inverted"), _battery("sensor.b", "standard", 2),
        _battery("sensor.old", n=3, power_config=False),
        {"type": "battery", "stat_energy_to_home": "sensor.h",
         "stat_energy_from_solar": "sensor.s", "stat_rate": "sensor.made",
         "power_config": {"stat_rate_to_home": "sensor.hw"}},
        _grid("sensor.meter", "inverted")]}, quiet=True)
    assert [battery_declared_kind(ed, e) for e in (
        "sensor.a", "sensor.b", "sensor.old", "sensor.made", "sensor.unlisted")] == [
        "inverted", "standard", "none", "per_direction", "none"]
    assert grid_declared_kind(ed, "sensor.meter") == "inverted"
    assert battery_declared_kind(None, "sensor.a") == "none"
    assert battery_declared_kind(MagicMock(), "sensor.a") == "none"


@pytest.mark.parametrize("w", [1500.0, -1500.0])
def test_each_final_kind_reads_right_from_the_first_read(w):
    two = {"type": "battery", "stat_energy_from": "sensor.out1",
           "stat_energy_to": "sensor.in1", "power_config": {
               "stat_rate_from": "sensor.dis", "stat_rate_to": "sensor.chg"}}
    made = {"type": "battery", "stat_energy_to_home": "sensor.out1",
            "stat_energy_from_solar": "sensor.in1", "stat_rate": "sensor.b",
            "power_config": {"stat_rate_to_home": "sensor.dis"}}
    pair = {"type": "grid", "stat_energy_from": "sensor.imp",
            "stat_energy_to": "sensor.exp", "power_config": {
                "stat_rate_from": "sensor.g_in", "stat_rate_to": "sensor.g_out"}}
    for battery in (_battery("sensor.a", "inverted"), two, made):
        for grid in (_grid(kind="inverted"), pair):
            home = Home(battery, grid, battery_w=w, grid_w=-w)
            for n in (1, 8):
                p = home.cycle(n)
                assert (p.battery_power, p.grid_power) == (w, -w)


# ── 2. A final direction stands ────────────────────────────────────────────

def test_nothing_stands_against_a_final_direction():
    """A brand default, a saved lock and a vote all say the opposite."""
    store = {"battery_detected": {FLEET: True}, "battery_inverted": {FLEET: True},
             "battery_basis": "sensor", "battery_counters": "own",
             "battery_learned_on": {FLEET: "sensor.a"},
             "declared_rule": "final", "grid_declared_rule": "final",
             "grid_detected": True, "grid_inverted": True,
             "grid_source": "combined:sensor.meter"}
    home = Home(_battery(kind="inverted"), _grid(kind="inverted"), store=store,
                brand="powerwall", battery_w=1500.0, grid_w=1000.0)
    p = home.cycle(8)
    assert (p.battery_power, p.grid_power) == (1500.0, 1000.0)
    assert home.reader.battery_sign_from() == home.reader.grid_sign_from() == "declared"


def test_counters_that_disagree_raise_a_repair_and_turn_nothing(repairs):
    home = Home(_battery(kind="inverted"), _grid(kind="inverted"),
                battery_w=1500.0, grid_w=1000.0)
    home.swap = True
    p = home.cycle(12)
    assert (p.battery_power, p.grid_power) == (1500.0, 1000.0)
    assert repairs == {
        "battery": (REPAIR["declared"], "sensor.a", "sensor.out1"),
        "grid": (REPAIR["declared"], "sensor.meter", "sensor.imp")}
    home.swap = False
    home.cycle(3)
    assert repairs == {}, "gone when they agree"


def test_a_repair_left_by_the_reader_before_goes(repairs):
    repairs["battery"] = ("old", "sensor.x", None)
    Home(_battery(kind="inverted"), battery_w=1500.0).cycle()
    assert repairs == {}


def test_one_of_two_batteries_is_final_the_other_learns(repairs):
    home = Home(_battery("sensor.a", "inverted"), _battery("sensor.b", "standard", 2),
                battery_w=-1500.0)
    p = home.cycle(8)
    assert [p.batteries[b].power_w for b in ("b1", "b2")] == [-1500.0, -1500.0]
    assert (home.lock("b1"), home.lock("b2")) == (None, True)
    assert repairs == {}


# ── 3. Standard still learns ───────────────────────────────────────────────

@pytest.mark.parametrize("brand", ["huawei_solar", None])
def test_a_standard_sensor_in_sems_sign_is_learned_right(brand, repairs):
    """A home that left "Standard" on sensors that count SEM's way. A known
    brand reads right at once; any other after the counters voted."""
    home = Home(_battery(), _grid(), brand=brand, battery_w=1500.0, grid_w=1000.0)
    if brand:
        first = home.cycle()
        assert (first.battery_power, first.grid_power) == (1500.0, 1000.0)
    p = home.cycle(8)
    assert (p.battery_power, p.grid_power) == (1500.0, 1000.0)
    assert home.lock() is False and home.reader._grid_sign_inverted is False
    assert repairs == {}


def test_a_standard_sensor_in_has_sign_is_right_from_the_first_read():
    home = Home(_battery("sensor.b"), _grid("sensor.meter2"),
                battery_w=-1500.0, grid_w=1000.0)
    for n in (1, 8):
        p = home.cycle(n)
        assert (p.battery_power, p.grid_power) == (-1500.0, 1000.0)
    assert home.lock() is True


def test_with_no_counters_a_standard_sensor_reads_as_before():
    """Nothing could correct a wrong guess, so none is made."""
    battery = {"type": "battery", "stat_energy_from": "sensor.out1",
               "stat_rate": "sensor.a", "power_config": {"stat_rate": "sensor.a"}}
    grid = _grid()
    del grid["stat_energy_to"]
    home = Home(battery, grid, battery_w=1500.0, grid_w=-1000.0)
    p = home.cycle(4)
    assert (p.battery_power, p.grid_power) == (1500.0, -1000.0)
    assert home.reader.battery_sign_from() == home.reader.grid_sign_from() == "no_counters"


# ── 4. #1520: a sign belongs to its sensor ─────────────────────────────────

def _battery_story(home, sensor, reload):
    (home.reload if reload else home.settings)(_battery(sensor))


@pytest.mark.parametrize("reload", [True, False])
def test_six_swaps_and_each_sensor_reads_right(reload, repairs):
    home = Home(_battery("sensor.a"), battery_w=1500.0)
    home.cycle(8)
    for sensor in ("sensor.b", "sensor.a") * 3:
        _battery_story(home, sensor, reload)
        home.cycle()
        assert home.lock() is None, "the other sensor's sign is gone"
        assert home.cycle(8).battery_power == 1500.0
        assert home.lock() is (sensor == "sensor.b")
        assert home.reader.export_sign_state()["battery_learned_on"] == {FLEET: sensor}
    assert repairs == {}


def test_swaps_while_fix_battery_sign_is_on():
    """The path that kept the old sign: the flip was on, so the sign waited
    on the new sensor for as long as the flip stayed."""
    home = Home(_battery("sensor.a"), battery_w=1500.0)
    home.cycle(8)
    home.reload(_battery("sensor.b"), config={"battery_sign_user_flip": True})
    home.cycle()
    assert home.lock() is None and home.reader.legacy_flip_cleared is True
    assert home.cycle(8).battery_power == 1500.0


def test_a_sign_with_no_sensor_on_record_is_corrected_by_the_counters(repairs):
    """An older store does not say which sensor a sign was learned on. It is
    used, as before; the counters contradict it and it is learned again."""
    home = Home(_battery("sensor.a"), battery_w=1500.0, store={
        "battery_detected": {FLEET: True}, "battery_inverted": {FLEET: True},
        "battery_basis": "sensor", "battery_counters": "own"})
    assert home.cycle().battery_power == -1500.0
    assert home.cycle(20).battery_power == 1500.0
    assert home.lock() is False and repairs == {}


@pytest.mark.parametrize("reload", [True, False])
def test_the_grid_sign_belongs_to_its_meter_too(reload):
    home = Home(_grid("sensor.meter"), grid_w=1000.0)
    home.cycle(8)
    for meter in ("sensor.meter2", "sensor.meter") * 3:
        (home.reload if reload else home.settings)(_grid(meter))
        assert home.cycle(9).grid_power == 1000.0
        assert home.reader._grid_sign_inverted is (meter == "sensor.meter2")


def test_without_energy_settings_a_sign_of_another_sensor_is_not_used():
    home = Home(_battery("sensor.b"), battery_w=1500.0)
    home.cycle(8)
    store = home.reader.export_sign_state()
    for pick, shown in (("sensor.b", 1500.0), ("sensor.a", 1500.0)):
        r = sr.SensorReader(home.reader.hass, {"battery_power_sensor": pick})
        r.restore_sign_state(store)
        assert r.read_power().battery_power == shown


def test_a_home_without_energy_settings_reads_as_before(repairs):
    home = Home(battery_w=1500.0, grid_w=-1000.0)
    r = sr.SensorReader(home.reader.hass, {
        "battery_power_sensor": "sensor.a", "grid_power_sensor": "sensor.meter"})
    r._entity_owner = lambda e: ("template", None)
    for _ in range(6):
        p = r.read_power()
    assert (p.battery_power, p.grid_power) == (1500.0, -1000.0)
    assert repairs == {}


# ── 5. The check acts, once a day ──────────────────────────────────────────

@pytest.mark.parametrize("restart", [False, True])
def test_a_contradicted_sign_is_learned_again_once_then_a_repair(restart, repairs):
    home = Home(_battery("sensor.a"), _grid("sensor.meter"),
                battery_w=1500.0, grid_w=1000.0)
    home.cycle(8)

    def turned():
        home.way.update({"sensor.a": -home.way["sensor.a"],
                         "sensor.meter": -home.way["sensor.meter"]})
        p = home.cycle(60)
        return p.battery_power, p.grid_power

    assert turned() == (1500.0, 1000.0), "a helper edited in place: learned again"
    assert repairs == {}
    if restart:
        home.reload(_battery("sensor.a"), _grid("sensor.meter"))
    home.now += 3600
    assert turned() == (-1500.0, -1000.0), "no second turn within a day"
    assert repairs == {
        "battery": (REPAIR["unsure"], "sensor.a", "sensor.in1"),
        "grid": (REPAIR["unsure"], "sensor.meter", "sensor.exp")}
    home.way.update({"sensor.a": -home.way["sensor.a"],
                     "sensor.meter": -home.way["sensor.meter"]})
    home.cycle(3)
    assert repairs == {}
    home.now += 90000
    assert turned() == (1500.0, 1000.0), "a day later it may learn again"


def test_a_few_small_samples_drop_nothing():
    home = Home(_battery("sensor.a"), battery_w=5000.0)
    home.cycle(20)
    home.way["sensor.a"], home.battery_w = -1, 150.0
    home.cycle(8)
    assert home.lock() is False


# ── 6. The user's own turn is the last word ────────────────────────────────

FLIP = {"battery_sign_user_flip": True}


def test_a_flip_wins_over_everything(repairs):
    home = Home(_battery("sensor.a"), battery_w=1500.0)
    home.cycle(8)
    home.reload(_battery("sensor.a"), config=FLIP)
    home.swap = False                       # the counters contradict the flip
    assert {home.cycle().battery_power for _ in range(40)} == {-1500.0}
    assert home.lock() is False and repairs == {}
    assert home.reader.battery_sign_from() == "turned"


def test_a_flip_and_a_final_direction_the_flip_wins_and_a_repair_says_so(repairs):
    home = Home(_battery(kind="inverted"), _grid(kind="inverted"),
                battery_w=1500.0, grid_w=1000.0)
    home.cycle(3)
    opts = home.reader.user_flip_options(dict(FLIP), True)
    home.reload(_battery(kind="inverted"), _grid(kind="inverted"), config=opts)
    for _ in range(12):
        p = home.cycle()
        assert (p.battery_power, p.grid_power) == (-1500.0, -1000.0)
    assert repairs == {"battery": (REPAIR["turned"], "sensor.a", None),
                       "grid": (REPAIR["turned"], "sensor.meter", None)}
    home.reload(_battery(kind="inverted"), _grid(kind="inverted"), config={})
    p = home.cycle()
    assert (p.battery_power, p.grid_power) == (1500.0, 1000.0) and repairs == {}


def test_an_old_flip_that_undid_a_learned_sign_does_not_turn_the_declared_one():
    """Before this build an Inverted battery with a wrong saved sign read
    wrong, and the tap put it right. The declaration now does the same: the
    reading stays what the user saw."""
    store = {"battery_detected": {FLEET: True}, "battery_inverted": {FLEET: True},
             "battery_basis": "sensor", "battery_counters": "own",
             "battery_learned_on": {FLEET: "sensor.a"},
             "grid_detected": True, "grid_inverted": True,
             "grid_source": "combined:sensor.meter"}
    home = Home(_battery(kind="inverted"), _grid(kind="inverted"), store=store,
                config={**FLIP, "grid_sign_user_flip": True,
                        "grid_sign_user_flip_source": "combined:sensor.meter"},
                battery_w=1500.0, grid_w=1000.0)
    for _ in range(3):
        p = home.cycle(3)
        assert (p.battery_power, p.grid_power) == (1500.0, 1000.0)
        home.reload(_battery(kind="inverted"), _grid(kind="inverted"))


def test_an_old_flip_with_no_sign_learned_reads_the_same():
    """A store from before the first guess: the guess would turn the reading
    the user had put right."""
    old = {"grid_detected": False, "grid_inverted": False, "battery_detected": {},
           "battery_inverted": {}, "battery_basis": "sensor", "battery_counters": "own"}
    home = Home(_battery("sensor.b"), _grid("sensor.meter2"), store=old,
                config={**FLIP, "grid_sign_user_flip": True,
                        "grid_sign_user_flip_source": "combined:sensor.meter2"},
                battery_w=1500.0, grid_w=1000.0)
    for _ in range(3):
        p = home.cycle(5)
        assert (p.battery_power, p.grid_power) == (1500.0, 1000.0)
        home.reload(_battery("sensor.b"), _grid("sensor.meter2"))


def test_a_flip_tapped_on_a_first_guess_turns_it_after_the_reload():
    home = Home(_battery("sensor.a"), _grid("sensor.meter"),
                battery_w=1500.0, grid_w=1000.0)
    p = home.cycle()                        # guessed, not learned yet
    assert (p.battery_power, p.grid_power) == (-1500.0, -1000.0)
    opts = home.reader.user_flip_options(dict(FLIP), True)
    home.reload(_battery("sensor.a"), _grid("sensor.meter"), config=opts)
    for _ in range(3):
        p = home.cycle(5)
        assert (p.battery_power, p.grid_power) == (1500.0, 1000.0)
        home.reload(_battery("sensor.a"), _grid("sensor.meter"))


# ── 7. Said in plain words ─────────────────────────────────────────────────

def test_the_diagnostics_say_where_the_sign_comes_from():
    words = {}
    for kind, config in (("inverted", {}), ("standard", {}), ("standard", FLIP)):
        home = Home(_battery("sensor.a", kind), battery_w=1500.0, config=config)
        home.cycle(8)
        d = home.reader.battery_sign_diagnostics()
        words[d["sign_from"]] = d["sign_from_words"]
    assert words == {"declared": "declared in Home Assistant",
                     "learned": "learned from the kWh counters",
                     "turned": "turned by you"}
    assert sr.SensorReader.SIGN_FROM_WORDS["no_counters"] == "no counters to learn from"


# ── 8. An update never turns a working reading over ────────────────────────

BOTH = {"battery": (_ri_win := sr._ri.SIGN_COUNTERS_WIN, "sensor.b", None),
        "grid": (_ri_win, "sensor.meter2", None)}


def _old_store(inverted, battery="sensor.b", meter="combined:sensor.meter2", **drop):
    """What the version before this one saved with both signs learned."""
    store = {"grid_detected": True, "grid_inverted": inverted, "grid_source": meter,
             "battery_detected": {FLEET: True}, "battery_inverted": {FLEET: inverted},
             "battery_basis": "sensor", "battery_counters": "own",
             "battery_learned_on": {FLEET: battery}}
    for key in drop.get("without", ()):
        del store[key]
    return store


def _declared(kind="inverted"):
    return _battery("sensor.b", kind), _grid("sensor.meter2", kind)


def _watts(p):
    return p.battery_power, p.grid_power


@pytest.mark.parametrize("without", [(), ("battery_learned_on", "grid_source")])
def test_a_wrong_declaration_does_not_turn_a_working_reading(without, repairs):
    """The sensors count Home Assistant's way, the user picked Inverted, and
    SEM had learned the truth: it reads right before and after the update."""
    home = Home(*_declared(), store=_old_store(True, without=without),
                battery_w=1500.0, grid_w=1000.0)
    assert _watts(home.cycle()) == (1500.0, 1000.0), "the first read after the update"
    assert repairs == {}, "nothing is claimed before the counters spoke"
    assert _watts(home.cycle(6)) == (1500.0, 1000.0)
    assert repairs == BOTH
    # it stays that way over restarts, idle or not
    home.battery_w = home.grid_w = 0.0
    home.reload(*_declared())
    home.cycle(3)
    assert repairs == BOTH
    home.battery_w, home.grid_w = -1500.0, -1000.0
    assert _watts(home.cycle(20)) == (-1500.0, -1000.0)


def test_correcting_the_declaration_clears_the_repair(repairs):
    for reload in (True, False):
        home = Home(*_declared(), store=_old_store(True), battery_w=1500.0, grid_w=1000.0)
        home.cycle(8)
        assert repairs == BOTH
        (home.reload if reload else home.settings)(*_declared("standard"))
        assert _watts(home.cycle()) == (1500.0, 1000.0)
        assert repairs == {}, "gone on the first read, not once counters move"
        assert _watts(home.cycle(8)) == (1500.0, 1000.0)
        assert home.lock() is True, "the learned sign agrees, so it stays"


def test_the_counters_confirm_the_declaration(repairs):
    """The learned sign was the wrong one. SEM reads as before until the
    counters say so, then the declaration is final for good."""
    store = _old_store(True, "sensor.a", "combined:sensor.meter")
    sources = _battery(kind="inverted"), _grid(kind="inverted")
    home = Home(*sources, store=store, battery_w=1500.0, grid_w=1000.0)
    assert _watts(home.cycle(3)) == (-1500.0, -1000.0)
    assert _watts(home.cycle(8)) == (1500.0, 1000.0)
    assert home.reader._declared_held == {} and repairs == {}
    assert home.reader.battery_sign_from() == home.reader.grid_sign_from() == "declared"
    home.swap = True
    home.reload(*sources)
    assert _watts(home.cycle(20)) == (1500.0, 1000.0), "final from then on"


def test_without_evidence_it_reads_as_before_the_update(repairs):
    home = Home(*_declared(), store=_old_store(True), battery_w=1500.0, grid_w=1000.0)
    for _ in range(4):
        home.kwh = dict.fromkeys(home.kwh, 100.0)       # the counters stand still
        assert _watts(home.cycle()) == (1500.0, 1000.0)
        home.reload(*_declared())
    assert repairs == {} and len(home.reader._declared_held) == 2


def test_the_start_bursts_of_the_counters_decide_nothing(repairs):
    store = _old_store(True, "sensor.a", "combined:sensor.meter")
    home = Home(_battery(kind="inverted"), _grid(kind="inverted"), store=store,
                battery_w=1500.0, grid_w=1000.0)
    home.reader._sign_vote_warmup = 12
    assert _watts(home.cycle(11)) == (-1500.0, -1000.0)


def test_a_newly_picked_sensor_follows_its_declaration_at_once():
    home = Home(*_declared(), store=_old_store(True), battery_w=1500.0, grid_w=1000.0)
    home.cycle(8)
    home.reload(_battery("sensor.a", "inverted"), _grid("sensor.meter", "inverted"))
    assert _watts(home.cycle()) == (1500.0, 1000.0)
    assert home.reader._declared_held == {}


@pytest.mark.parametrize("reload", [True, False])
def test_a_declaration_changed_after_the_update_wins_at_once(reload):
    """Learned on Standard; the user picks Inverted, then
    Standard again. Each is their act: the old sign never stands against it."""
    home = Home(*_declared("standard"), store=_old_store(True),
                battery_w=1500.0, grid_w=1000.0)
    home.cycle(8)
    go = home.reload if reload else home.settings
    go(*_declared("inverted"))
    assert _watts(home.cycle()) == (-1500.0, -1000.0)
    assert home.lock() is None and home.reader._grid_sign_detected is False
    go(*_declared("standard"))
    assert _watts(home.cycle()) == (1500.0, 1000.0)


@pytest.mark.parametrize("brand", ["huawei_solar", None])
def test_a_standard_home_keeps_its_learned_sign_exactly(brand, repairs):
    """Standard in the Energy settings, sensors that count SEM's way, "no
    correction" learned: the declaration says the opposite and changes
    nothing, on the first read or any later one."""
    sources = _battery("sensor.a"), _grid("sensor.meter")
    home = Home(*sources, store=_old_store(False, "sensor.a", "combined:sensor.meter"),
                brand=brand, battery_w=1500.0, grid_w=1000.0)
    for _ in range(3):
        for _ in range(8):
            assert _watts(home.cycle()) == (1500.0, 1000.0)
            assert home.lock() is False
            assert home.reader._grid_sign_detected is True
        home.reload(*sources)
    assert repairs == {} and home.reader._sign_relearned_at == {}


def test_an_entry_saved_again_as_standard_is_no_change():
    """An entry from before the dialog asked gets "Standard" written when
    it is saved for another reason: nobody picked it."""
    old = _battery("sensor.a", power_config=False)
    home = Home(old, store=_old_store(False, "sensor.a"), battery_w=1500.0)
    home.cycle(3)
    home.reload(_battery("sensor.a"))
    assert home.cycle().battery_power == 1500.0 and home.lock() is False


def test_an_old_reading_under_a_flip_of_another_sensor_stays():
    """The old version read the new sensor by the old sign and the flip."""
    home = Home(_battery("sensor.b", "inverted"), store=_old_store(False, "sensor.x"),
                config=FLIP, battery_w=1500.0)
    for _ in range(12):
        assert home.cycle().battery_power == 1500.0


def test_each_battery_of_a_fleet_is_kept_too(repairs):
    store = {"battery_detected": {"b1": True, "b2": True},
             "battery_inverted": {"b1": True, "b2": False},
             "battery_basis": "sensor", "battery_counters": "own",
             "battery_learned_on": {"b1": "sensor.b", "b2": "sensor.a"}}
    home = Home(_battery("sensor.b", "inverted"), _battery("sensor.a", "inverted", 2),
                store=store, battery_w=1500.0)
    for _ in range(8):
        p = home.cycle()
        assert [p.batteries[b].power_w for b in ("b1", "b2")] == [1500.0, 1500.0]
    assert repairs == {"battery_b1": BOTH["battery"]}


def test_a_flip_on_a_final_direction_survives_an_older_version():
    # a brand default the older version starts from, against the declaration
    home = Home(_battery(kind="inverted"), battery_w=1500.0, brand="powerwall")
    home.cycle()
    home.reload(_battery(kind="inverted"), config=FLIP)
    assert home.cycle().battery_power == -1500.0
    state, basis = home.reader.export_sign_state(), home.reader.export_battery_basis()
    older = {k: state[k] for k in ("battery_detected", "battery_inverted")}
    r = home.reader
    home.start(_battery(kind="inverted"))
    home.reader.restore_sign_state(older, basis=basis)
    assert home.reader is not r and home.cycle().battery_power == -1500.0


# ── 9. Several grid meters ─────────────────────────────────────────────────

def _meters(*names):
    return [_grid(n) for n in names]


def test_a_sum_of_meters_is_named_by_its_meters():
    home = Home(*_meters("sensor.meter", "sensor.meter"), grid_w=1000.0,
                way={"sensor.meter3": 1, "sensor.meter4": -1, "sensor.meter5": -1})
    home.settings(*_meters("sensor.meter", "sensor.meter3"))
    assert home.cycle(8).grid_power == 2000.0
    assert home.reader._grid_source_key == "sum:sensor.meter+sensor.meter3"
    home.reload(*_meters("sensor.meter3", "sensor.meter"))      # another order
    assert home.cycle().grid_power == 2000.0 and home.reader._grid_sign_detected
    home.reload(*_meters("sensor.meter4", "sensor.meter5"))     # as many, others
    home.cycle()
    assert home.reader._grid_sign_detected is False
    assert home.cycle(8).grid_power == 2000.0


@pytest.mark.parametrize("flip", [False, True])
def test_a_sum_saved_by_its_number_reads_the_same_then_the_counters_decide(flip):
    config = {"grid_sign_user_flip": True, "grid_sign_user_flip_source": "sum:2"} if flip else {}
    for lock, first, later in ((True, 2000.0, 2000.0), (False, -2000.0, 2000.0)):
        home = Home(*_meters("sensor.meter4", "sensor.meter5"),
                    way={"sensor.meter4": -1, "sensor.meter5": -1},
                    store=_old_store(lock, meter="sum:2"), config=config, grid_w=1000.0)
        sign = -1 if flip else 1
        assert home.cycle().grid_power == sign * first
        # a flip is the user's word: nothing is learned under it
        assert home.cycle(20).grid_power == (sign * first if flip else later)


def test_a_change_to_standard_drops_a_sign_that_disagrees():
    """An Inverted home whose learned sign agreed: the sign is still saved.
    The user picks Standard, so it goes and learning starts from that."""
    home = Home(_battery("sensor.a", "inverted"), _grid("sensor.meter", "inverted"),
                store=_old_store(False, "sensor.a", "combined:sensor.meter"),
                battery_w=1500.0, grid_w=1000.0)
    assert _watts(home.cycle(8)) == (1500.0, 1000.0) and home.lock() is False
    home.reload(_battery("sensor.a"), _grid("sensor.meter"))
    assert _watts(home.cycle()) == (-1500.0, -1000.0) and home.lock() is None
    assert _watts(home.cycle(8)) == (1500.0, 1000.0), "the counters decide"
