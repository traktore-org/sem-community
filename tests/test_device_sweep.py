from types import SimpleNamespace

import pytest

from custom_components.solar_energy_management.const import DOMAIN
from custom_components.solar_energy_management.utils.device_sweep import (
    stale_device_ids,
    sweep_stale_devices,
)


def _device(device_id: str, identifier: str, entities: dict | None = None):
    return SimpleNamespace(
        id=device_id,
        identifiers={(DOMAIN, identifier)},
        entities=entities or {},
    )


def test_stale_charger_battery_and_inverter_devices_are_removed():
    devices = [
        _device("charger_old", "charger_gone"),
        _device("charger_active", "charger_ok"),
        _device("battery_old", "battery_b3"),
        _device("battery_active", "battery_b1"),
        _device("inverter", "inverter"),
        _device("sem", "sem"),
    ]

    stale = stale_device_ids(
        devices,
        active_charger_ids={"ok"},
        active_battery_ids={"b1"},
    )

    assert stale == {"charger_old", "battery_old", "inverter"}


def test_device_with_entities_is_not_removed():
    devices = [
        _device("charger_old", "charger_gone", {"sensor.sem_x": object()}),
        _device("inverter", "inverter", {"sensor.sem_y": object()}),
    ]

    assert stale_device_ids(
        devices, active_charger_ids=set(), active_battery_ids=set(),
    ) == set()


def test_positional_charger_ids_match_the_platform_fallback():
    devices = [_device("charger_one", "charger_ev_charger_1")]

    assert stale_device_ids(
        devices,
        active_charger_ids={"ev_charger_1"},
        active_battery_ids=set(),
    ) == set()


@pytest.mark.asyncio
async def test_sweep_removes_a_stale_charger_device(monkeypatch):
    class Registry:
        def __init__(self, devices):
            self.devices = devices
            self.removed = []

        def async_remove_device(self, device_id):
            self.removed.append(device_id)

    registry = Registry([_device("charger_gone", "charger_gone")])
    monkeypatch.setattr(
        "custom_components.solar_energy_management.utils.device_sweep"
        ".dr.async_get",
        lambda hass: registry,
    )
    monkeypatch.setattr(
        "custom_components.solar_energy_management.utils.device_sweep"
        ".dr.async_entries_for_config_entry",
        lambda registry, entry_id: registry.devices,
    )
    coordinator = SimpleNamespace(
        config={"ev_chargers": [{"id": "ok"}]},
        _sensor_reader=SimpleNamespace(
            _energy_dashboard_config=SimpleNamespace(
                battery_power_list=[],
                battery_power_pairs=[],
            ),
        ),
    )

    class Hass:
        async def async_block_till_done(self) -> None:
            return None

    removed = await sweep_stale_devices(
        Hass(), SimpleNamespace(entry_id="entry"), coordinator,
    )

    assert removed == 1
    assert registry.removed == ["charger_gone"]
