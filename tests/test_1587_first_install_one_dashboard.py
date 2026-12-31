"""(#1587) A first install builds the dashboard once and restarts once.

An install with "Generate dashboard" ticked builds the SEM dashboard right
after its first setup and then asks Home Assistant to restart. The first
setup also says welcome and stores that it did, and storing it reloads
SEM. Each setup pass started a timer of its own for the dashboard, so the
first install built it twice and asked for two restarts.

Now SEM stores its own markers without a reload, the timer ends with the
setup that started it, and "built" is read again when the timer fires.
Pinned here, on a real Home Assistant:

* a first install (no welcome said yet) sets SEM up once, builds once and
  restarts once;
* a reload before the build has run starts no second one;
* a build that failed is tried again by the next setup, and then once.
"""
from __future__ import annotations

import logging
from datetime import timedelta

from homeassistant.config_entries import ConfigEntryState
from homeassistant.util import dt as dt_util

from custom_components.solar_energy_management.tests.ha_plugin import (
    async_fire_time_changed, async_mock_service,
)

from .test_1523_cov_root_setup import SEM_LOG, _set_up, _unload

CREATED = "sem_dashboard_success"
WELCOME = "sem_first_install_welcome"


async def _first_install(hass, entry, monkeypatch, tmp_path):
    """An entry as the install flow leaves it: the dashboard is asked for,
    and nothing has been said or built yet."""
    monkeypatch.setattr(hass.config, "config_dir", str(tmp_path))
    notes = async_mock_service(hass, "persistent_notification", "create")
    restarts = async_mock_service(hass, "homeassistant", "restart")
    entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, "generate_dashboard_on_install": True})
    assert "_welcome_notification_fired" not in entry.options
    assert "_install_dashboard_generated" not in entry.options
    return notes, restarts


async def _later(hass, seconds: float) -> None:
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=seconds))
    await hass.async_block_till_done()


def _count(notes, notification_id: str) -> int:
    return len([n for n in notes if n.data.get("notification_id") == notification_id])


async def test_a_first_install_builds_the_dashboard_once_and_restarts_once(
        sem_real_hass, sem_config_entry, hass_storage, monkeypatch, tmp_path,
        caplog):
    hass, entry = sem_real_hass, sem_config_entry
    notes, restarts = await _first_install(hass, entry, monkeypatch, tmp_path)

    with caplog.at_level(logging.INFO, logger=SEM_LOG):
        await _set_up(hass, entry)
        # the welcome was said and stored, and that did not reload SEM
        assert _count(notes, WELCOME) == 1
        assert entry.options["_welcome_notification_fired"] is True
        assert "Config options updated, reloading integration" not in caplog.text
        await _later(hass, 3)             # the dashboard timer
        await _later(hass, 10)            # the restart it asks for
        await _later(hass, 10)

    assert entry.options["_install_dashboard_generated"] is True
    assert hass_storage["lovelace.sem-next"]["data"]["config"]["views"]
    assert _count(notes, CREATED) == 1
    assert len(restarts) == 1
    assert caplog.text.count(
        "Install flow opted in to dashboard generation") == 1
    # storing "built" did not reload SEM either
    assert "Config options updated, reloading integration" not in caplog.text
    assert caplog.text.count(
        "Solar Energy Management integration setup completed successfully") == 1
    assert entry.state is ConfigEntryState.LOADED
    await _unload(hass, entry)


async def test_a_reload_before_the_build_starts_no_second_one(
        sem_real_hass, sem_config_entry, hass_storage, monkeypatch, tmp_path):
    hass, entry = sem_real_hass, sem_config_entry
    notes, restarts = await _first_install(hass, entry, monkeypatch, tmp_path)

    await _set_up(hass, entry)
    for _ in range(2):                    # the user saves options twice at once
        assert await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()
    await _later(hass, 3)
    await _later(hass, 10)

    assert _count(notes, CREATED) == 1 and len(restarts) == 1
    await _unload(hass, entry)


async def test_a_failed_build_is_tried_again_by_the_next_setup_and_then_once(
        sem_real_hass, sem_config_entry, hass_storage, monkeypatch, tmp_path,
        caplog):
    from custom_components.solar_energy_management.features.dashboard_generator import (
        DashboardGenerator,
    )

    async def _nothing(self, **_kwargs):
        return {}

    hass, entry = sem_real_hass, sem_config_entry
    notes, restarts = await _first_install(hass, entry, monkeypatch, tmp_path)
    with monkeypatch.context() as broken:
        broken.setattr(DashboardGenerator, "generate_dashboard", _nothing)
        with caplog.at_level(logging.ERROR, logger=SEM_LOG):
            await _set_up(hass, entry)
            await _later(hass, 3)
        assert caplog.text.count("Post-install dashboard generation failed") == 1
        assert "_install_dashboard_generated" not in entry.options

    # the next setup tries again, and that one works
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    await _later(hass, 3)
    await _later(hass, 10)
    assert entry.options["_install_dashboard_generated"] is True
    assert _count(notes, CREATED) == 1 and len(restarts) == 1
    await _unload(hass, entry)
