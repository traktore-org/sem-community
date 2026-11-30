"""(#1424) "Now until full" on the charger card: the three Now ends all work.

The card used to send ``always_max`` to the four-option mode select
("Option always_max is not valid ... valid options are: sun, sun_tariff, now,
off"). "Until full" is the untimed Now, stored as ``always_max``; it is written
through the option service. Leaving it for a timed Now (until the plan's next
block, or a time) must also give the stored strategy back, or the timed Now
never ends.
"""
from __future__ import annotations

import pytest

from custom_components.solar_energy_management.const import DOMAIN

from .test_services_real import _seed_sem_input_sensors, _setup_sem

CID = "ev_charger_1"


async def _up(hass, entry):
    _seed_sem_input_sensors(hass)
    for n in ("left", "right"):
        hass.states.async_set(f"sensor.test_wb_{n}_charging_power", "0", {"unit_of_measurement": "W"})
        hass.states.async_set(f"number.test_wb_{n}_max_current", "0", {"unit_of_measurement": "A"})
        hass.states.async_set(f"binary_sensor.test_wb_{n}_cable_connected", "off")
        hass.states.async_set(f"sensor.test_wb_{n}_status", "idle")
    await _setup_sem(hass, entry)
    return entry.runtime_data


def _stored(entry):
    return {c["id"]: c["charge_mode"] for c in entry.options["ev_chargers"]}[CID]


async def _set_mode(hass, mode):
    await hass.services.async_call(
        DOMAIN, "set_option",
        {"options": {"ev_chargers": [{"id": CID, "charge_mode": mode}]}},
        blocking=True)
    await hass.async_block_till_done()


@pytest.mark.asyncio
async def test_until_full_is_stored_and_ends_a_running_timed_now(
    sem_real_hass, sem_multi_wallbox_config_entry,
):
    hass, entry = sem_real_hass, sem_multi_wallbox_config_entry
    await _up(hass, entry)     # set_option reloads the entry: read runtime_data fresh
    await _set_mode(hass, "now")
    assert entry.runtime_data._plan_overrides.get(CID) is not None        # a timed Now runs
    await _set_mode(hass, "always_max")                       # the card's "until full"
    assert _stored(entry) == "always_max"
    assert entry.runtime_data._plan_overrides.get(CID) is None, "a timed Now must not mask until-full"


@pytest.mark.asyncio
async def test_a_timed_now_started_from_until_full_gives_the_strategy_back(
    sem_real_hass, sem_multi_wallbox_config_entry,
):
    hass, entry = sem_real_hass, sem_multi_wallbox_config_entry
    await _up(hass, entry)     # set_option reloads the entry: read runtime_data fresh
    await _set_mode(hass, "always_max")
    assert _stored(entry) == "always_max"
    await _set_mode(hass, "now")                              # the card's "until plan"
    rec = entry.runtime_data._plan_overrides.get(CID)
    assert rec is not None and rec.action == "force" and rec.user_now
    assert _stored(entry) != "always_max", "or the timed Now never ends"


@pytest.mark.asyncio
async def test_a_chosen_end_time_from_until_full_gives_the_strategy_back(
    sem_real_hass, sem_multi_wallbox_config_entry,
):
    hass, entry = sem_real_hass, sem_multi_wallbox_config_entry
    await _up(hass, entry)     # set_option reloads the entry: read runtime_data fresh
    await _set_mode(hass, "always_max")
    await hass.services.async_call(
        DOMAIN, "plan_override",
        {"device_id": CID, "action": "force", "minutes": 90,
         "user_now": True, "fixed_end": True}, blocking=True)
    await hass.async_block_till_done()
    assert entry.runtime_data._plan_overrides.get(CID) is not None
    assert _stored(entry) != "always_max"
