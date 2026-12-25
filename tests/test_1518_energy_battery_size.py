"""#1518 — the battery size from Home Assistant's Energy settings.

Home Assistant 2026.12 keeps a size per battery there: ``capacity`` (kWh) or
``entity_capacity`` (a sensor in an energy unit). SEM asked for its own and
planned every untouched home on 15 kWh.

Now, while nobody set SEM's own size, a pack takes the size of ITS entry
there, and the home the sum over the batteries SEM reads. A size the user
set in SEM stays, and then no pack takes one from there either. A size
sensor that stops reading keeps its last size of the run.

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
    r = _reader(states, config)
    if sources:
        r.set_energy_dashboard_config(_ed(*sources))
    c = NS(config=config, _sensor_reader=r, _detected_battery_capacity_kwh=0.0,
           _battery_adapters=None)
    c.energy_settings_battery_kwh = (
        lambda: SEMCoordinator.energy_settings_battery_kwh(c))
    c._pack_share_kwh = lambda bid, power=None: SEMCoordinator._pack_share_kwh(c, bid, power)
    return r, c, states


def _size(c):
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
    r, _, _ = _home(None, _battery(1, capacity=10), _battery(2, capacity=5),
                    battery_capacity_kwh=DEFAULT, battery_capacity_kwhs=[8.0, 0])
    assert r._unit_size_kwh("sensor.b1", 0) == 8.0
    assert r._unit_size_kwh("sensor.b2", 1) == 5.0
    # …and the home's one number stays SEM's: the packs are summed anyway
    assert r.energy_settings_size_kwh() is None


def test_one_of_two_without_a_size_is_not_the_homes_size():
    r, c, _ = _home(None, _battery(1, capacity=10), _battery(2),
                    battery_capacity_kwh=DEFAULT)
    assert c.energy_settings_battery_kwh() is None
    assert _size(c) == DEFAULT
    assert r._unit_size_kwh("sensor.b1", 0) == 10.0     # its own stays its own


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


def test_a_change_in_the_energy_settings_counts_without_a_restart():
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
    r.set_energy_dashboard_config(_ed(_battery(1)))      # the size was removed
    assert _size(c) == DEFAULT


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


def test_a_stand_in_reader_gives_no_size():
    c = NS(_sensor_reader=MagicMock())
    assert SEMCoordinator.energy_settings_battery_kwh(c) is None
    assert SEMCoordinator.energy_settings_battery_kwh(NS()) is None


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
