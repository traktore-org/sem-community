"""(#1362) A battery that gives power under the reserve set in SEM is named.

The reporter set 35 % on both packs; the inverter ran them down to 5.5 %.
SEM takes the reserve as the level the inverter stops at, so the plan showed
"battery empty, house buys" while the battery fed the house.
"""
from types import SimpleNamespace

import pytest

from custom_components.solar_energy_management.consts.battery_modes import (
    lowest_set_reserve_of,
)
from custom_components.solar_energy_management.coordinator.health_check import (
    HealthCheck,
)


def _power(soc, giving_w, **kw):
    base = dict(battery_soc=soc, battery_discharge_power=giving_w,
                battery_soc_known=True, battery_soc_unavailable=False,
                battery_power_unavailable=False)
    base.update(kw)
    return SimpleNamespace(**base)


def _run(hc, power, reserve, cycles):
    out = []
    for _ in range(cycles):
        out = hc.check_reserve_holds(power, reserve)
    return out


def test_his_evening_is_named():
    hc = HealthCheck()
    out = _run(hc, _power(5.5, 900.0), 35.0, HealthCheck._RESERVE_CYCLES)
    assert len(out) == 1
    assert "6%" in out[0] and "35% reserve" in out[0] and "900 W" in out[0]


def test_not_before_the_readings_in_a_row():
    hc = HealthCheck()
    assert _run(hc, _power(5.5, 900.0), 35.0,
                HealthCheck._RESERVE_CYCLES - 1) == []


def test_one_reading_at_rest_starts_the_count_again():
    hc = HealthCheck()
    _run(hc, _power(5.5, 900.0), 35.0, HealthCheck._RESERVE_CYCLES - 1)
    assert hc.check_reserve_holds(_power(5.5, 0.0), 35.0) == []
    assert hc.check_reserve_holds(_power(5.5, 900.0), 35.0) == []


@pytest.mark.parametrize("power, reserve", [
    (_power(5.5, 900.0), None),                      # no reserve was set
    (_power(31.0, 900.0), 35.0),                     # inside the margin
    (_power(60.0, 900.0), 35.0),                     # above the reserve
    (_power(5.5, 150.0), 35.0),                      # not giving
    (_power(0.0, 900.0, battery_soc_known=False), 35.0),
    (_power(0.0, 900.0, battery_soc_unavailable=True), 35.0),
    (_power(5.5, 0.0, battery_power_unavailable=True), 35.0),
])
def test_silent(power, reserve):
    hc = HealthCheck()
    assert _run(hc, power, reserve, HealthCheck._RESERVE_CYCLES + 5) == []


def test_run_all_checks_carries_it():
    from custom_components.solar_energy_management.coordinator.types import (
        PowerReadings,
    )
    hc = HealthCheck()
    p = PowerReadings()
    p.battery_soc = 5.5
    p.battery_power = -900.0
    p.battery_discharge_power = 900.0
    p.home_consumption_power = 900.0
    out = []
    for _ in range(HealthCheck._RESERVE_CYCLES):
        out = hc.run_all_checks(p, set_reserve=35.0)
    assert any("35% reserve" in v for v in out)
    assert not any("reserve" in v for v in hc.run_all_checks(p))


@pytest.mark.parametrize("cfg, per_battery, want", [
    ({}, False, None),                                         # the default
    ({"battery_reserve_soc": None}, False, None),
    ({"battery_reserve_soc": 0}, False, 0.0),                  # 0 is a choice
    ({"battery_reserve_soc": 30}, False, 30.0),
    ({"battery_reserve_socs": [35.0, 35.0]}, True, 35.0),      # the reporter
    ({"battery_reserve_socs": [35.0, 10.0]}, True, 10.0),
    ({"battery_reserve_socs": [35.0, None]}, True, 20.0),      # unset = 20 %
    ({"battery_reserve_socs": [None, None]}, True, None),
    # no per-battery controls: the install-wide key, the slots are not read
    ({"battery_reserve_socs": [35.0, 35.0]}, False, None),
    ({"battery_reserve_soc": "x"}, False, None),
    # per-battery controls: the install-wide key drives no pack
    ({"battery_reserve_soc": 35, "battery_reserve_socs": []}, True, None),
    ({"battery_reserve_soc": 35}, True, None),
])
def test_lowest_set_reserve(cfg, per_battery, want):
    assert lowest_set_reserve_of(cfg, per_battery) == want


def test_a_slot_the_list_lacks_is_the_default():
    from custom_components.solar_energy_management.consts.battery_modes import (
        fleet_reserve_soc_of,
    )
    cfg = {"battery_reserve_socs": [10.0]}
    assert fleet_reserve_soc_of(cfg, True, count=2) == 20.0
    assert lowest_set_reserve_of(cfg, True, count=2) == 10.0
    # no list at all: every pack shows 20 %, a leftover 35 % drives none
    stale = {"battery_reserve_soc": 35}
    assert fleet_reserve_soc_of(stale, True, count=2) == 20.0


def _pack(soc, w):
    return SimpleNamespace(soc_pct=soc, power_w=w)


def test_each_pack_by_its_own_level():
    """One pack empty and at rest, one giving from 51 %: a low fleet level
    that gives, and no pack under its reserve gives anything."""
    hc = HealthCheck()
    p = _power(28.0, 900.0, batteries={"b1": _pack(5.0, 0.0),
                                       "b2": _pack(51.0, -900.0)})
    assert _run(hc, p, 35.0, HealthCheck._RESERVE_CYCLES + 2) == []
    p = _power(28.0, 900.0, batteries={"b1": _pack(5.0, -600.0),
                                       "b2": _pack(51.0, -300.0)})
    out = _run(hc, p, 35.0, HealthCheck._RESERVE_CYCLES)
    assert len(out) == 1 and "600 W at 5%" in out[0]
    # a pack whose level was not read is not judged
    p = _power(0.0, 900.0, batteries={"b1": _pack(None, -900.0)})
    assert _run(HealthCheck(), p, 35.0, HealthCheck._RESERVE_CYCLES + 2) == []


def _coord(cfg, slugs):
    return SimpleNamespace(config=cfg, battery_control_slugs=slugs)


@pytest.mark.parametrize("cfg, slugs, want", [
    # the reporter
    ({"battery_reserve_socs": [35.0, 35.0],
      "battery_modes": ["self_consumption", "self_consumption"]},
     ("b1", "b2"), 35.0),
    # SEM keeps its hands off every pack: the reserve plans nothing
    ({"battery_reserve_socs": [35.0, 35.0], "battery_modes": ["off", "off"]},
     ("b1", "b2"), None),
    ({"battery_reserve_socs": [35.0, 35.0], "battery_modes": ["off", "auto"]},
     ("b1", "b2"), 35.0),
    ({"battery_reserve_soc": 30, "battery_mode": "off"}, ("b1",), None),
    ({"battery_reserve_soc": 30}, ("b1",), 30.0),
    ({}, ("b1",), None),
])
def test_set_reserve_for(cfg, slugs, want):
    from custom_components.solar_energy_management.coordinator import (
        coordinator as coord_mod,
    )
    assert coord_mod._set_reserve_for(_coord(cfg, slugs)) == want
