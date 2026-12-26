"""#1518 — the battery size from Home Assistant's Energy settings.

Home Assistant 2026.12 keeps a size per battery there: ``capacity`` (kWh) or
``entity_capacity`` (a sensor in an energy unit). SEM asked for its own and
planned every untouched home on 15 kWh.

Now, while the user set NO size in SEM (not the home's, not one battery's)
and every battery SEM reads has a size there, a pack takes the size of ITS
entry and the home the sum. Every reader of the saved size asks one
function (``saved_home_size``). A good size, once read, stays until another
good one replaces it; only the user goes back to SEM's saved size.

A whole-home meter (source type "home") is shown in the diagnostics
download only.
"""
from __future__ import annotations

from types import SimpleNamespace as NS
from unittest.mock import MagicMock

import pytest

from custom_components.solar_energy_management import diagnostics as diag
from custom_components.solar_energy_management import energy_setup as es
from custom_components.solar_energy_management import ha_energy_reader as her
from custom_components.solar_energy_management.consts.core import (
    DEFAULT_BATTERY_CAPACITY_KWH,
)
from custom_components.solar_energy_management.coordinator import coordinator as co
from custom_components.solar_energy_management.coordinator import (
    home_battery_size as hbs,
)
from custom_components.solar_energy_management.coordinator.charger_types import (
    BatteryPower,
)
from custom_components.solar_energy_management.coordinator.coordinator import (
    SEMCoordinator,
)
from custom_components.solar_energy_management.ha_energy_reader import (
    _parse_prefs,
    battery_units,
    unit_size,
)
from custom_components.solar_energy_management.tests.test_1164_force_charge_stall import (
    _reader,
    _state,
)

DEFAULT = float(DEFAULT_BATTERY_CAPACITY_KWH)
GRID = {"type": "grid",
        "flow_from": [{"stat_energy_from": "sensor.grid_import"}],
        "flow_to": [{"stat_energy_to": "sensor.grid_export"}],
        "power": [{"stat_rate": "sensor.grid_power"}]}
SOLAR = {"type": "solar", "stat_energy_from": "sensor.pv_kwh",
         "stat_rate": "sensor.pv"}
SIZE2 = "sensor.b2_size"


def _battery(n, **size):
    return {"type": "battery", "stat_energy_from": f"sensor.b{n}_out",
            "stat_energy_to": f"sensor.b{n}_in", "stat_rate": f"sensor.b{n}",
            **size}


def _ed(*sources):
    return _parse_prefs(MagicMock(), {
        "energy_sources": [GRID, SOLAR, *sources], "device_consumption": []},
        quiet=True)


def _home(states=None, *sources, **config):
    """A reader and the coordinator's two answers over it."""
    states = {} if states is None else states
    config = hbs.HomeConfig(config)                 # as the entry's setup builds it
    r = _reader(states, config)
    if sources:
        r.set_energy_dashboard_config(_ed(*sources))
    c = NS(config=config, _sensor_reader=r, _detected_battery_capacity_kwh=0.0,
           _battery_adapters=None)
    c.energy_settings_battery_kwh = (
        lambda: SEMCoordinator.energy_settings_battery_kwh(c))
    c.setup_presence = {}
    c._pack_share_kwh = lambda bid, power=None: SEMCoordinator._pack_share_kwh(c, bid, power)
    return r, c, states


def _size(c):
    c._sensor_reader.energy_settings_size_kwh()         # as each cycle does
    return SEMCoordinator.battery_capacity_kwh.fget(c)


def _fleet(r, c):
    """The fleet's size over the packs as the reader sizes them."""
    units = battery_units(r._energy_dashboard_config)
    power = NS(batteries={
        f"b{i + 1}": BatteryPower(battery_id=f"b{i + 1}", power_w=0.0, soc_pct=50.0,
                                  capacity_kwh=r._unit_size_kwh(unit, i))
        for i, unit in enumerate(units)})
    c.battery_capacity_kwh = _size(c)
    return SEMCoordinator.fleet_battery_capacity_kwh(c, power)


@pytest.fixture(autouse=True)
def _a_battery_is_seen(monkeypatch):
    monkeypatch.setattr(co, "battery_unseen", lambda coordinator: False)


# ── the parser keeps each battery's size by its own entry ────────────

def test_each_battery_keeps_its_own_size():
    ed = _ed(_battery(1, capacity=10), _battery(2, entity_capacity=SIZE2),
             _battery(3))
    assert unit_size(ed, "sensor.b1") == 10.0
    assert unit_size(ed, "sensor.b2") == SIZE2
    assert unit_size(ed, "sensor.b3") is None
    assert unit_size(ed, "sensor.other") is None
    assert unit_size(None, "sensor.b1") is None


def test_a_battery_found_from_its_counters_keeps_its_size(monkeypatch):
    def _found(hass, kind, sources, *rest):
        return [(pair, "sensor.found") for pair in sources] if kind == "battery" else []
    monkeypatch.setattr(her, "_derive_unit_power", _found)
    source = {"type": "battery", "stat_energy_from": "sensor.out",
              "stat_energy_to": "sensor.in", "capacity": 7.5}
    ed = _ed(source)
    assert battery_units(ed) == ["sensor.found"]
    assert unit_size(ed, "sensor.found") == 7.5


# ── one battery ──────────────────────────────────────────────────────

def test_one_battery_untouched_default_takes_home_assistants_size():
    r, c, _ = _home(None, _battery(1, capacity=10), battery_capacity_kwh=DEFAULT)
    assert _size(c) == 10.0
    assert r._unit_size_kwh("sensor.b1", 0) == 10.0
    assert c.energy_settings_battery_kwh() == 10.0


def test_a_size_never_saved_in_sem_counts_as_untouched():
    _, c, _ = _home(None, _battery(1, capacity=10))
    assert _size(c) == 10.0


def test_the_users_own_size_changes_nothing():
    r, c, _ = _home(None, _battery(1, capacity=10), battery_capacity_kwh=12.0)
    assert _size(c) == 12.0
    assert c.energy_settings_battery_kwh() is None
    assert r._unit_size_kwh("sensor.b1", 0) == 0.0      # as before: no size sensor


def test_no_size_there_is_the_default_as_before():
    _, c, _ = _home(None, _battery(1), battery_capacity_kwh=DEFAULT)
    assert _size(c) == DEFAULT


# ── two batteries ────────────────────────────────────────────────────

def test_two_batteries_are_summed_each_by_its_own_entry():
    states = {SIZE2: _state(5000, "Wh")}
    r, c, _ = _home(states, _battery(1, capacity=10),
                    _battery(2, entity_capacity=SIZE2),
                    battery_capacity_kwh=DEFAULT)
    assert r._unit_size_kwh("sensor.b1", 0) == 10.0
    assert r._unit_size_kwh("sensor.b2", 1) == 5.0
    assert _size(c) == 15.0
    assert _fleet(r, c) == 15.0


def test_two_batteries_and_the_users_own_size_plan_as_before():
    states = {SIZE2: _state(5000, "Wh")}
    r, c, _ = _home(states, _battery(1, capacity=10),
                    _battery(2, entity_capacity=SIZE2),
                    battery_capacity_kwh=20.0)
    assert [r._unit_size_kwh("sensor.b1", 0), r._unit_size_kwh("sensor.b2", 1)] == [0.0, 0.0]
    assert _size(c) == 20.0
    assert _fleet(r, c) == 20.0


def test_sems_own_size_for_one_battery_comes_first():
    r, c, _ = _home(None, _battery(1, capacity=10), _battery(2, capacity=5),
                    battery_capacity_kwh=DEFAULT, battery_capacity_kwhs=[8.0, 0])
    assert r._unit_size_kwh("sensor.b1", 0) == 8.0
    # one own size is an own size: nothing is taken from the Energy settings
    assert r._unit_size_kwh("sensor.b2", 1) == 0.0
    assert r.energy_settings_size_kwh() is None
    assert _size(c) == DEFAULT


@pytest.mark.parametrize("own", [[8.0, 0], [0, 6.0], [8.0, 6.0], [0.5]])
def test_any_own_size_keeps_the_home_as_it_was(own):
    r, c, _ = _home(None, _battery(1, capacity=10), _battery(2, capacity=5),
                    battery_capacity_kwh=DEFAULT, battery_capacity_kwhs=own)
    assert _size(c) == DEFAULT
    assert c.config.energy_battery_kwh is None
    with_energy = [r._unit_size_kwh(f"sensor.b{i + 1}", i) for i in range(2)]
    r.set_energy_dashboard_config(_ed(_battery(1), _battery(2)))
    assert with_energy == [r._unit_size_kwh(f"sensor.b{i + 1}", i) for i in range(2)]


def test_the_same_power_sensor_in_two_entries_is_not_used():
    twin = {**_battery(2, capacity=10), "stat_rate": "sensor.b1"}
    r, c, _ = _home(None, _battery(1, capacity=10), twin,
                    battery_capacity_kwh=DEFAULT)
    assert battery_units(r._energy_dashboard_config) == ["sensor.b1", "sensor.b1"]
    assert _size(c) == DEFAULT
    assert _fleet(r, c) == DEFAULT


def test_one_of_two_without_a_size_is_not_the_homes_size():
    r, c, _ = _home(None, _battery(1, capacity=10), _battery(2),
                    battery_capacity_kwh=DEFAULT)
    assert _size(c) == DEFAULT
    assert c.energy_settings_battery_kwh() is None
    # all of them or none: the packs stay as they were, too
    assert r._unit_size_kwh("sensor.b1", 0) == 0.0
    assert _fleet(r, c) == DEFAULT


# ── a size sensor ────────────────────────────────────────────────────

@pytest.mark.parametrize("value, unit, kwh", [
    (9600, "Wh", 9.6), (9.6, "kWh", 9.6), (0.0096, "MWh", 9.6)])
def test_a_size_sensor_is_converted_to_kwh(value, unit, kwh):
    _, c, _ = _home({SIZE2: _state(value, unit)},
                    _battery(2, entity_capacity=SIZE2),
                    battery_capacity_kwh=DEFAULT)
    assert _size(c) == pytest.approx(kwh)


@pytest.mark.parametrize("dark", ["unavailable", "unknown", None])
def test_a_sensor_that_stops_reading_keeps_its_last_size(dark):
    r, c, states = _home({SIZE2: _state(5, "kWh")},
                         _battery(2, entity_capacity=SIZE2),
                         battery_capacity_kwh=DEFAULT)
    assert _size(c) == 5.0
    if dark is None:
        del states[SIZE2]
    else:
        states[SIZE2] = _state(dark, "kWh")
    assert _size(c) == 5.0                               # not 0, not the default
    assert r._unit_size_kwh("sensor.b2", 0) == 5.0
    states[SIZE2] = _state(6, "kWh")
    assert _size(c) == 6.0


def test_a_sensor_not_read_yet_is_not_a_size():
    _, c, states = _home({SIZE2: _state("unavailable", "kWh")},
                         _battery(2, entity_capacity=SIZE2),
                         battery_capacity_kwh=DEFAULT)
    assert _size(c) == DEFAULT
    states[SIZE2] = _state(5, "kWh")
    assert _size(c) == 5.0


@pytest.mark.parametrize("bad", [(10, "%"), (10, ""), (5000, "W"), (500, "kWh"),
                                 ("abc", "kWh"), (0, "kWh")])
def test_a_good_size_stays_until_another_good_one(bad):
    r, c, states = _home({SIZE2: _state(10, "kWh")},
                         _battery(2, entity_capacity=SIZE2),
                         battery_capacity_kwh=DEFAULT)
    seen = [_size(c)]
    states[SIZE2] = _state(*bad)
    seen.append(_size(c))
    r._energy_dashboard_config = None                    # could not be read
    seen.append(_size(c))
    assert seen == [10.0, 10.0, 10.0]
    r.set_energy_dashboard_config(_ed(_battery(2, entity_capacity=SIZE2)))
    states[SIZE2] = _state(9000, "Wh")
    assert _size(c) == 9.0


def test_the_plan_waits_at_the_start_for_a_size_sensor(monkeypatch):
    r, c, states = _home({SIZE2: _state("unavailable", "kWh")},
                         _battery(2, entity_capacity=SIZE2),
                         battery_capacity_kwh=DEFAULT)
    monkeypatch.setattr(co, "presence_of", lambda coordinator: {})
    power = NS(battery_soc_unavailable=False)
    c._boot_monotonic = co.time.monotonic()
    assert r.energy_size_pending() is True
    assert co.battery_soc_ready_for_plan(c, power) is False
    c._boot_monotonic = co.time.monotonic() - 601.0      # ten minutes at most
    assert co.battery_soc_ready_for_plan(c, power) is True
    c._boot_monotonic = co.time.monotonic()
    states[SIZE2] = _state(5, "kWh")
    assert r.energy_size_pending() is False
    assert co.battery_soc_ready_for_plan(c, power) is True
    # a home with nothing there never waits
    r2, c2, _ = _home(None, _battery(1), battery_capacity_kwh=DEFAULT)
    c2._boot_monotonic = co.time.monotonic()
    assert r2.energy_size_pending() is False
    assert co.battery_soc_ready_for_plan(c2, power) is True


@pytest.mark.parametrize("value, unit", [(80, "%"), (5, ""), (5000, "W")])
def test_a_sensor_in_no_energy_unit_is_not_used(value, unit):
    _, c, _ = _home({SIZE2: _state(value, unit)},
                    _battery(2, entity_capacity=SIZE2),
                    battery_capacity_kwh=DEFAULT)
    assert _size(c) == DEFAULT


@pytest.mark.parametrize("size", [0.5, 150, -3, True, "ten"])
def test_a_size_outside_sems_own_range_is_not_used(size):
    _, c, _ = _home(None, _battery(1, capacity=size), battery_capacity_kwh=DEFAULT)
    assert _size(c) == DEFAULT


# ── the Energy settings over time ────────────────────────────────────

def test_energy_settings_that_arrive_after_the_start_are_taken_up():
    r, c, _ = _home(None, battery_capacity_kwh=DEFAULT)
    assert r._energy_dashboard_config is None
    assert _size(c) == DEFAULT
    r.set_energy_dashboard_config(_ed(_battery(1, capacity=10)))
    assert _size(c) == 10.0


def test_a_change_in_the_energy_settings_counts_without_a_restart(caplog):
    r, c, states = _home({SIZE2: _state(6, "kWh")}, _battery(1, capacity=10),
                         battery_capacity_kwh=DEFAULT)
    assert _size(c) == 10.0
    r.set_energy_dashboard_config(_ed(_battery(1, capacity=8)))
    assert _size(c) == 8.0
    # a sensor that is not reading yet: the last size stays, not the default
    r.set_energy_dashboard_config(_ed(_battery(1, entity_capacity="sensor.new")))
    assert _size(c) == 8.0
    states["sensor.new"] = _state(9, "kWh")
    assert _size(c) == 9.0
    caplog.set_level("INFO")
    r.set_energy_dashboard_config(_ed(_battery(1)))      # the user took it out
    assert [_size(c), _size(c)] == [DEFAULT, DEFAULT]
    assert caplog.text.count("no longer used") == 1      # said once


def test_setting_sems_own_size_at_run_time_wins_at_once():
    _, c, _ = _home(None, _battery(1, capacity=10), battery_capacity_kwh=DEFAULT)
    assert _size(c) == 10.0
    c.config["battery_capacity_kwh"] = 12.5              # the dict the reader holds
    assert _size(c) == 12.5


# ── no battery ───────────────────────────────────────────────────────

def test_no_battery_in_the_energy_settings_is_no_size():
    r, c, _ = _home(None, {"type": "solar", "stat_energy_from": "sensor.pv2"},
                    battery_capacity_kwh=DEFAULT)
    assert r.energy_settings_size_kwh() is None
    assert _size(c) == DEFAULT


def test_an_unseen_battery_is_still_zero(monkeypatch):
    monkeypatch.setattr(co, "battery_unseen", lambda coordinator: True)
    _, c, _ = _home(None, _battery(1, capacity=10), battery_capacity_kwh=DEFAULT)
    assert _size(c) == 0.0


def test_a_stand_in_gives_no_size():
    assert SEMCoordinator.energy_settings_battery_kwh(NS(config=MagicMock())) is None
    assert SEMCoordinator.energy_settings_battery_kwh(NS()) is None
    mock = MagicMock()
    assert hbs.saved_home_size(mock, 7) is mock.get.return_value
    mock.get.assert_called_with("battery_capacity_kwh", 7)


# ── one answer for every reader of the saved size ────────────────────

@pytest.mark.parametrize("config", [
    {}, {"battery_capacity_kwh": 0}, {"battery_capacity_kwh": None},
    {"battery_capacity_kwh": 15}, {"battery_capacity_kwh": 15.0},
    {"battery_capacity_kwh": 12.5}, {"battery_capacity_kwh": "12"},
    {"battery_capacity_kwh": 15, "battery_capacity_kwhs": [8.0, 0]},
    {"battery_capacity_kwh": 12.5, "energy": 10.0},
    {"battery_capacity_kwh": 15, "battery_capacity_kwhs": [0, 6], "energy": 10.0},
])
@pytest.mark.parametrize("default", [None, 0, 0.0, 10.0, 15])
def test_without_an_energy_size_in_force_it_is_config_get(config, default):
    config = dict(config)
    energy = config.pop("energy", None)
    if energy:
        config = _noted(config, energy)
    got = hbs.saved_home_size(config, default)
    want = config.get("battery_capacity_kwh", default)
    assert got == want and type(got) is type(want)


@pytest.mark.parametrize("saved", [{}, {"battery_capacity_kwh": 15},
                                   {"battery_capacity_kwh": 0},
                                   {"battery_capacity_kwh": 15,
                                    "battery_capacity_kwhs": [0, 0]}])
def test_the_energy_size_is_in_force_only_with_no_own_size(saved):
    assert hbs.saved_home_size(_noted(saved, 10.0), 15) == 10.0


def _noted(config, kwh):
    out = hbs.HomeConfig(config)
    hbs.note_energy_size(out, kwh)
    return out


# ── the Energy size is beside the config, never in it ────────────────

def test_the_noted_size_is_no_key_and_no_copy_carries_it():
    import copy
    import json
    saved = {"battery_capacity_kwh": 15, "other": 1}
    config = _noted(saved, 10.0)
    assert hbs.saved_home_size(config) == 10.0
    assert config == saved and list(config) == list(saved)
    assert json.loads(json.dumps(config)) == saved
    for plain in (dict(config), {**config}, config.copy(), copy.copy(dict(config)),
                  {**config, "x": 1}, config | {}):
        assert type(plain) is dict
        assert hbs.saved_home_size(plain) == 15         # what a writer would save
    # a plain dict cannot hold it at all
    plain = dict(saved)
    hbs.note_energy_size(plain, 10.0)
    assert plain == saved and hbs.saved_home_size(plain) == 15
    # only the what-if's baseline asks for a copy that keeps it
    assert hbs.saved_home_size(hbs.with_energy_size(config)) == 10.0
    assert hbs.with_energy_size(config) == saved


def test_the_entry_setup_builds_the_config_that_can_hold_it():
    import pathlib
    root = pathlib.Path(her.__file__).resolve().parent
    init = (root / "__init__.py").read_text(encoding="utf-8")
    assert "full_config = HomeConfig({**entry.data, **entry.options})" in init
    assert "SEMCoordinator(hass, full_config)" in init
    for path in root.rglob("*.py"):
        if "tests" in path.parts or "node_modules" in path.parts:
            continue
        assert "_energy_settings_battery_kwh" not in path.read_text(encoding="utf-8"), path


# ── the night tracker asks the size when it uses it ──────────────────

def test_the_night_tracker_gets_the_size_in_force_each_time():
    r, c, states = _home({SIZE2: _state("unavailable", "kWh")},
                         _battery(2, entity_capacity=SIZE2),
                         battery_capacity_kwh=DEFAULT)
    r.energy_settings_size_kwh()
    # still waiting for the first good read: not the default, "cannot know"
    c._boot_monotonic = co.time.monotonic()
    assert co.night_tracker_size(c) is None
    # a sensor that never reads well holds it ten minutes, not the whole run
    c._boot_monotonic = co.time.monotonic() - 601.0
    assert r.energy_size_pending() is True
    assert co.night_tracker_size(c) == DEFAULT
    c._boot_monotonic = co.time.monotonic()
    states[SIZE2] = _state(5, "kWh")
    r.energy_settings_size_kwh()
    assert co.night_tracker_size(c) == 5.0
    # nothing in the Energy settings, or an own size: the saved one, as before
    _, plain, _ = _home(None, _battery(1), battery_capacity_kwh=DEFAULT)
    assert co.night_tracker_size(plain) == DEFAULT
    _, own, _ = _home(None, _battery(1, capacity=10), battery_capacity_kwh=12.0)
    assert co.night_tracker_size(own) == 12.0
    assert co.night_tracker_size(NS(config={})) is None


def test_the_tracker_is_handed_the_size_before_every_tick():
    import inspect
    src = inspect.getsource(SEMCoordinator._record_battery_night)
    assert "capacity_kwh=night_tracker_size(self)" in src
    assert src.index("tr.capacity_kwh = night_tracker_size(self)") < src.index("tr.tick(")


def test_a_gap_while_the_size_is_waiting_is_not_bridged():
    from custom_components.solar_energy_management.coordinator.battery_night import (
        BatteryNightTracker,
    )
    def bridged(size):
        tracker = BatteryNightTracker(reserve_soc=20, capacity_kwh=DEFAULT)
        tracker._phase, tracker._soc_start = "night", 80.0
        tracker.capacity_kwh = size                  # as before every tick
        tracker._bridge_hole(3600.0, NS(soc=70.0, soc_available=True))
        return tracker._bridge_failed, tracker._bridged_j

    assert bridged(None) == (True, 0.0)              # the night stays refused
    failed, joules = bridged(10.0)
    assert failed is False and joules == pytest.approx(10.0 * 0.10 * 3.6e6)


def test_the_readers_of_the_saved_size_get_the_one_in_force():
    from custom_components.solar_energy_management.analytics.simulation import (
        battery_sim,
    )
    from custom_components.solar_energy_management.coordinator.battery_charge_scheduler import (
        SchedulerConfig,
    )
    from custom_components.solar_energy_management.coordinator.energy_calculator import (
        EnergyCalculator,
    )
    r, c, _ = _home(None, _battery(1, capacity=10), battery_capacity_kwh=DEFAULT,
                    update_interval=10)
    assert _size(c) == 10.0
    config = c.config
    assert config.energy_battery_kwh == 10.0 and "energy_battery_kwh" not in config
    assert SchedulerConfig.from_config(config).battery_capacity_kwh == 10.0
    assert SchedulerConfig.from_config(config).battery_usable_capacity_kwh == pytest.approx(9.5)
    assert EnergyCalculator(config, MagicMock())._daily_ceiling("battery_charge") == 30.0
    params = battery_sim.SimParams.from_config(config)
    assert params.capacity_kwh == 10.0
    assert battery_sim.real_capacity_kwh(config, params) == 10.0
    # the what-if's baseline is a copy that keeps the size in force
    assert battery_sim.SimParams.from_config(
        hbs.with_energy_size(config)).capacity_kwh == 10.0
    # a what-if of exactly the default is still the what-if's size
    what_if = battery_sim.sim_config(config, battery_sim.SimParams.from_config(
        config, capacity_kwh=DEFAULT))
    assert hbs.saved_home_size(what_if) == DEFAULT


def test_nothing_reads_the_saved_size_but_the_one_function():
    import ast
    import pathlib
    import re
    root = pathlib.Path(her.__file__).resolve().parent
    settings = {"coordinator/home_battery_size.py", "config_flow.py",
                "number.py", "energy_setup.py"}
    key = "battery_capacity_kwh"

    def is_key(node):
        return isinstance(node, ast.Constant) and node.value == key

    bad = []
    for path in sorted(root.rglob("*.py")):
        rel = path.relative_to(root).as_posix()
        if (rel in settings or rel.startswith(("tests/", "scripts/", "node_modules/"))
                or "/tests/" in rel or "graphify-out" in rel):
            continue
        source = path.read_text(encoding="utf-8")
        if re.search(r"(?<![A-Z_])SIZE_KEY\b", source):
            bad.append(f"{rel}: uses SIZE_KEY")
        for node in ast.walk(ast.parse(source)):
            if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                    and node.func.attr in ("get", "pop", "setdefault")
                    and node.args and is_key(node.args[0])):
                bad.append(f"{rel}:{node.lineno}")
            elif (isinstance(node, ast.Subscript) and is_key(node.slice)
                  and isinstance(node.ctx, ast.Load)
                  and not (isinstance(node.value, ast.Name)
                           and node.value.id == "BOUNDS")):
                bad.append(f"{rel}:{node.lineno}")
    assert not bad, ("ask saved_home_size() for the saved battery size "
                     "(#1518):\n" + "\n".join(bad))


# ── nothing is offered back to the Energy settings ───────────────────

def test_a_size_read_from_the_energy_settings_is_never_offered_back():
    hass = MagicMock()
    battery = es._Battery(power="sensor.b1", charge="sensor.b1_in",
                          discharge="sensor.b1_out",
                          capacity=es._picked_size(DEFAULT))
    known = es.Known(battery=battery, battery_count=1)
    for source in (_battery(1, capacity=10), _battery(1)):
        kinds = [g.kind for g in es._battery_field_gaps(hass, known, set(), [source])]
        assert "battery_capacity" not in kinds


# ── the whole-home meter: shown, never used ──────────────────────────

HOME = {"type": "home", "stat_energy_to": "sensor.house_kwh",
        "stat_rate": "sensor.house_w"}


def test_the_home_meter_is_read_from_the_energy_settings():
    assert _ed(HOME).home_meter_power == "sensor.house_w"
    assert _ed({"type": "home", "stat_energy_to": "sensor.house_kwh"}).home_meter_power is None
    assert _ed().home_meter_power is None


def test_the_download_shows_the_meter_beside_sems_own_sum():
    hass = MagicMock()
    hass.states.get = {"sensor.house_w": _state(2.5, "kW")}.get
    coordinator = NS(_ed_raw_config=_ed(HOME))
    block = diag._home_meter(hass, coordinator, {
        "home_consumption_power": 800.0, "ev_power": 1600.0})
    assert block["meter_sensor"] == "sensor.house_w"
    assert block["meter_w"] == 2500.0
    assert (block["sem_home_w"], block["sem_ev_w"]) == (800.0, 1600.0)
    assert block["sem_home_plus_ev_w"] == 2400.0
    assert "battery" in block["note"] and "car" in block["note"]
    assert diag._home_meter(hass, coordinator, {})["sem_home_plus_ev_w"] is None


def test_no_home_meter_is_no_block():
    hass = MagicMock()
    assert diag._home_meter(hass, NS(_ed_raw_config=_ed()), {}) is None
    assert diag._home_meter(hass, NS(), {}) is None


def test_the_home_meter_feeds_nothing_but_the_download():
    import pathlib
    root = pathlib.Path(her.__file__).resolve().parent
    users = sorted(
        p.relative_to(root).as_posix() for p in root.rglob("*.py")
        if "tests" not in p.parts and "home_meter_power" in p.read_text(encoding="utf-8"))
    assert users == ["diagnostics.py", "ha_energy_reader.py"]


def test_the_plan_and_the_night_tracker_share_one_wait():
    import inspect
    assert "energy_size_awaited(coordinator)" in inspect.getsource(co.battery_soc_ready_for_plan)
    assert "energy_size_awaited(coordinator)" in inspect.getsource(co.night_tracker_size)
    src = inspect.getsource(co)
    assert src.count("energy_size_pending") == 1          # asked in one place only
