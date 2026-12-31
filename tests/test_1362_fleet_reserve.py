"""(#1362) One fleet floor: the highest of the packs' own reserves.

The plan, the day and night sizing and the refill budget read one floor
(``_battery_floor_for``). With per-battery controls each pack stops at its
own reserve, so that floor is the highest of them; without, the install-wide
reserve drives every pack, exactly as before.
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from custom_components.solar_energy_management.consts.battery_modes import (
    DEFAULT_BATTERY_RESERVE_SOC,
    battery_floor_of,
    fleet_reserve_soc_of,
    reserve_soc_of,
)
from custom_components.solar_energy_management.coordinator import coordinator as coord_mod


def _coord(cfg):
    return SimpleNamespace(config=dict(cfg), hass=None)


class TestFleetReserve:
    def test_two_packs_with_their_own_reserves_take_the_highest(self):
        cfg = {"battery_reserve_socs": [35.0, 25.0]}
        assert fleet_reserve_soc_of(cfg, per_battery=True) == 35.0
        assert coord_mod._battery_floor_for(_coord(cfg)) == (35.0, "reserve")

    def test_an_empty_slot_is_the_default_the_control_shows(self):
        cfg = {"battery_reserve_socs": [None, 10.0], "battery_reserve_soc": 50.0}
        assert fleet_reserve_soc_of(cfg, per_battery=True) == DEFAULT_BATTERY_RESERVE_SOC

    def test_one_battery_keeps_the_install_wide_reserve(self):
        """One pack has no per-battery controls: the install-wide key
        drives it, a stale list is not read."""
        cfg = {"battery_reserve_socs": [40.0], "battery_reserve_soc": 25.0}
        assert coord_mod._battery_floor_for(_coord(cfg)) == (25.0, "reserve")

    def test_no_own_reserves_is_exactly_as_before(self):
        for cfg in ({}, {"battery_reserve_soc": None},
                    {"battery_reserve_soc": 30.0}):
            assert fleet_reserve_soc_of(cfg) == reserve_soc_of(cfg)
            assert coord_mod._battery_floor_for(_coord(cfg)) == battery_floor_of(cfg)

    def test_the_inverter_floor_still_wins_when_higher(self):
        cfg = {"battery_reserve_socs": [35.0, 35.0]}
        assert battery_floor_of(cfg, 50.0, per_battery=True) == (50.0, "inverter")
        assert battery_floor_of(cfg, 10.0, per_battery=True) == (35.0, "reserve")


class TestEachPackUnchanged:
    def test_each_pack_still_stops_at_its_own(self):
        """The live decide reads the pack's own config, not the fleet's."""
        assert reserve_soc_of({"battery_reserve_soc": 25.0}) == 25.0
        assert reserve_soc_of({"battery_reserve_soc": 35.0}) == 35.0

    def test_the_per_pack_config_hands_each_its_slot(self):
        owner = SimpleNamespace(
            config={"battery_reserve_socs": [35.0, 25.0],
                    "battery_reserve_soc": None},
            battery_control_slugs=("b1", "b2"))
        cfgs = [coord_mod.SEMCoordinator._per_battery_config(owner, i, 2)
                for i in range(2)]
        assert [reserve_soc_of(c) for c in cfgs] == [35.0, 25.0]
        assert coord_mod._battery_floor_for(owner)[0] == 35.0


class TestTheRefillAndNightReaders:
    @pytest.mark.parametrize("cfg,expected", [
        ({"battery_reserve_socs": [35.0, 35.0]}, 35.0),
        ({"battery_reserve_soc": 30.0}, 30.0),
        ({}, DEFAULT_BATTERY_RESERVE_SOC),
    ])
    def test_the_fleet_reserve_reader(self, cfg, expected):
        assert coord_mod._fleet_reserve_for(_coord(cfg)) == expected
