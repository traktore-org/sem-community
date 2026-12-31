"""(2.3.0 review) A guard stop's record reaches the disk the moment it changes.

``_save_ev_session_state`` only sets the record in memory; the disk write is
throttled to once per 120 s. A hard crash inside that window lost the record:
the yielded charger SEM stopped stayed stopped, with nothing to hand it back.
Creating or releasing a guard-stop record now writes the store at once.
"""
from __future__ import annotations

import inspect
import re
from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.solar_energy_management.coordinator import guard_hand_back as ghb
from custom_components.solar_energy_management.coordinator.coordinator import (
    SEMCoordinator,
)
from custom_components.solar_energy_management.coordinator.storage import SEMStorage


def _storage(hass):
    st = SEMStorage.__new__(SEMStorage)
    st.hass = hass
    st._daily_data = {}
    st._energy_data = {}
    st._closed = False
    st._loaded = True
    st._last_daily_save_ts = float("-inf")
    st._daily_store = MagicMock()
    st._daily_store.async_save = AsyncMock()
    return st


@pytest.mark.asyncio
async def test_a_guard_stop_record_is_on_disk_at_once_not_after_120_s():
    hass = MagicMock()
    st = _storage(hass)
    coord = SEMCoordinator.__new__(SEMCoordinator)
    coord._storage = st
    coord._guard_stops = {"ev_charger": {"sent": [], "since": 1.0}}
    # the throttle was just used: the next throttled save would be refused
    st._last_daily_save_ts = __import__("time").monotonic()
    coord._save_ev_session_state = lambda: st.set_ev_session_state(
        {"guard_stops": ghb.to_store(coord)})
    await coord._flush_guard_stops()
    st._daily_store.async_save.assert_awaited_once()
    written = st._daily_store.async_save.await_args.args[0]
    assert written["ev_session"]["guard_stops"]["ev_charger"]["since"] == 1.0


@pytest.mark.asyncio
async def test_a_crash_after_the_stop_keeps_the_record_for_the_fresh_start():
    hass = MagicMock()
    st = _storage(hass)
    coord = SEMCoordinator.__new__(SEMCoordinator)
    coord._storage = st
    coord._guard_stops = {"ev_charger": {"sent": [], "since": 7.0}}
    coord._save_ev_session_state = lambda: st.set_ev_session_state(
        {"guard_stops": ghb.to_store(coord)})
    await coord._flush_guard_stops()
    disk = st._daily_store.async_save.await_args.args[0]   # what a crash leaves
    fresh = SEMCoordinator.__new__(SEMCoordinator)
    ghb.from_store(fresh, disk["ev_session"]["guard_stops"])
    assert fresh._guard_stops["ev_charger"]["since"] == 7.0


def test_every_record_change_flushes():
    """The one charger loop (#1462) hands a changed record to the flush, not
    only to the in-memory save: after each charger's cycle and after the
    fleet step (two calls, plus the definition)."""
    src = inspect.getsource(SEMCoordinator)
    assert len(re.findall(r"_flush_guard_stops\(", src)) >= 3
