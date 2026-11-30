"""(#1455) The car's battery size SEM plans with reads as set on the card.

@Schariez saved 81 kWh. SEM planned with 81, but the Devices row said
"not set". The per-charger number told the card whether the size is the
owner's (``set_by_user``) by comparing the stored size with a "factory
default" that setup built from that same stored size (or the flat size SEM
falls back to). The two were always equal, so a saved size without the
card's own flag always read "not set".

The rule: the size is unset only when the size SEM uses for this car is the
setup form's 40 kWh and the owner never confirmed it. These tests run the
real ``number.async_setup_entry`` and compare the flag with the size the
backend reads (``EVTaperDetector.capacity_kwh``).
"""
from __future__ import annotations

import itertools
from unittest.mock import MagicMock

import pytest

from custom_components.solar_energy_management.consts.core import (
    DEFAULT_EV_BATTERY_CAPACITY_KWH,
)
from custom_components.solar_energy_management.coordinator.ev_taper_detector import (
    EVTaperDetector,
)

KEY = "ev_battery_capacity_kwh"
FLAG = f"{KEY}_by_owner"
FACTORY = DEFAULT_EV_BATTERY_CAPACITY_KWH


async def _numbers(chargers, **flat):
    """The real setup; ``coordinator.config`` is the merged store, as at run time."""
    from custom_components.solar_energy_management.number import async_setup_entry

    entry = MagicMock()
    entry.entry_id = "entry_1455"
    entry.data = {}
    entry.options = {"ev_chargers": chargers, **flat}
    coordinator = MagicMock()
    coordinator.last_update_success = True
    coordinator.config_entry = entry
    coordinator.config = {**entry.data, **entry.options}
    coordinator.hass.config.currency = "EUR"
    entry.runtime_data = coordinator
    added: list = []
    await async_setup_entry(MagicMock(), entry, lambda ents: added.extend(ents))
    return added, coordinator


def _ent(entities, key):
    return next(e for e in entities if getattr(e.entity_description, "key", None) == key)


async def _cap(chargers, cid="c1", **flat):
    ents, coord = await _numbers(chargers, **flat)
    return _ent(ents, f"charger_{cid}_{KEY}"), coord


@pytest.mark.unit
class TestTheReportedCase:
    async def test_a_saved_size_without_the_flag_reads_set(self):
        # the add-charger form saves the size it shows; it sets no flag
        num, _ = await _cap([{"id": "c1", "name": "BMW", KEY: 81}])
        assert num.native_value == 81
        assert num.extra_state_attributes == {"set_by_user": True}

    async def test_the_flat_size_sem_falls_back_to_reads_set(self):
        num, _ = await _cap([{"id": "c1", "name": "BMW"}], **{KEY: 81})
        assert num.native_value == 81
        assert num.extra_state_attributes == {"set_by_user": True}

    async def test_the_second_charger_reads_its_own_saved_size(self):
        ents, _ = await _numbers([{"id": "c1", KEY: 60, FLAG: True},
                                  {"id": "c2", "name": "BMW", KEY: 81}])
        assert _ent(ents, f"charger_c2_{KEY}").extra_state_attributes == {"set_by_user": True}


@pytest.mark.unit
class TestTheFactorySizeStaysUnset:
    async def test_nothing_saved(self):
        num, _ = await _cap([{"id": "c1"}])
        assert num.native_value == FACTORY
        assert num.extra_state_attributes == {"set_by_user": False}

    async def test_the_setup_forms_40_saved(self):
        num, _ = await _cap([{"id": "c1", KEY: FACTORY}])
        assert num.extra_state_attributes == {"set_by_user": False}

    async def test_a_flat_40(self):
        num, _ = await _cap([{"id": "c1"}], **{KEY: FACTORY})
        assert num.extra_state_attributes == {"set_by_user": False}

    async def test_an_own_40_beats_a_flat_81(self):
        # SEM uses the charger's own 40 (car_setting), so the card says unset
        num, _ = await _cap([{"id": "c1", KEY: FACTORY}], **{KEY: 81})
        assert num.extra_state_attributes == {"set_by_user": False}

    async def test_a_confirmed_40_is_set(self):
        num, _ = await _cap([{"id": "c1", KEY: FACTORY, FLAG: True}])
        assert num.extra_state_attributes == {"set_by_user": True}

    async def test_a_null_size_falls_back_like_sem(self):
        num, _ = await _cap([{"id": "c1", KEY: None}], **{KEY: 81})
        assert num.extra_state_attributes == {"set_by_user": True}
        num, _ = await _cap([{"id": "c1", KEY: None}])
        assert num.extra_state_attributes == {"set_by_user": False}


@pytest.mark.unit
class TestEdges:
    async def test_an_id_less_charger_reads_its_own_entry(self):
        # the build names it "ev_charger"; the flag must read that same entry
        num, _ = await _cap([{"name": "BMW", KEY: 81}], cid="ev_charger", **{KEY: FACTORY})
        assert num.extra_state_attributes == {"set_by_user": True}

    async def test_a_null_consumption_and_phase_count_show_what_sem_uses(self):
        ents, _ = await _numbers([{"id": "c1", "ev_kwh_per_100km": None, "ev_phases": None}],
                                 ev_kwh_per_100km=21)
        assert _ent(ents, "charger_c1_ev_kwh_per_100km").native_value == 21
        assert _ent(ents, "charger_c1_ev_phases").native_value == 3


@pytest.mark.unit
class TestOtherNumbersMakeNoClaim:
    async def test_only_the_car_size_says_whose_it_is(self):
        """The flag needs a factory value to compare with; the other numbers
        have none (their default was built from their own stored value)."""
        ents, _ = await _numbers([{"id": "c1", "ev_kwh_per_100km": 22, "ev_min_current": 8}])
        for ent in ents:
            key = getattr(ent.entity_description, "key", "")
            if key.startswith("charger_c1_") and not key.endswith(KEY):
                assert "set_by_user" not in (ent.extra_state_attributes or {}), key


@pytest.mark.unit
async def test_the_flag_agrees_with_the_size_sem_plans_with():
    """Oracle over every store shape: "unset" only when SEM plans with the
    factory size, and a "set" row shows the size SEM plans with."""
    owns = [None, "absent", FACTORY, 81, 52.5, "81", "40"]
    flats = [None, FACTORY, 81]
    flags = [False, True]
    seen_unset = seen_set = 0
    for own, flat, flag in itertools.product(owns, flats, flags):
        charger = {"id": "c1"}
        if own != "absent":
            charger[KEY] = own
        if flag:
            charger[FLAG] = True
        top = {} if flat is None else {KEY: flat}
        num, coord = await _cap([charger], **top)
        used = EVTaperDetector(coord.config, "c1").capacity_kwh
        is_set = num.extra_state_attributes["set_by_user"]
        case = (own, flat, flag)
        if is_set:
            seen_set += 1
            assert float(num.native_value) == used, case
        else:
            seen_unset += 1
            assert used == FACTORY, case
            # a size the owner typed and confirmed is never unset
            assert not charger.get(FLAG), case
    assert seen_set and seen_unset
