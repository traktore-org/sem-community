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


def test_stale_charger_and_battery_devices_are_removed():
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

    assert stale == {"charger_old", "battery_old"}


def test_inverter_device_is_not_removed_by_the_sweep():
    """Core inverter entities live on the inverter device; deleting it would
    take them with it (#1547)."""
    devices = [_device("inverter", "inverter"), _device("sem", "sem")]

    assert (
        stale_device_ids(
            devices,
            active_charger_ids=set(),
            active_battery_ids=set(),
        )
        == set()
    )


def test_device_with_entities_is_not_removed():
    devices = [
        _device("charger_old", "charger_gone", {"sensor.sem_x": object()}),
        _device("inverter", "inverter", {"sensor.sem_y": object()}),
    ]

    assert (
        stale_device_ids(
            devices,
            active_charger_ids=set(),
            active_battery_ids=set(),
        )
        == set()
    )


def test_positional_charger_ids_match_the_platform_fallback():
    devices = [_device("charger_one", "charger_ev_charger_1")]

    assert (
        stale_device_ids(
            devices,
            active_charger_ids={"ev_charger_1"},
            active_battery_ids=set(),
        )
        == set()
    )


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
        "custom_components.solar_energy_management.utils.device_sweep.dr.async_get",
        lambda hass: registry,
    )
    monkeypatch.setattr(
        "custom_components.solar_energy_management.utils.device_sweep"
        ".dr.async_entries_for_config_entry",
        lambda registry, entry_id: registry.devices,
    )
    monkeypatch.setattr(
        "custom_components.solar_energy_management.utils.device_sweep.er.async_get",
        lambda hass: None,
    )
    monkeypatch.setattr(
        "custom_components.solar_energy_management.utils.device_sweep.er.async_entries_for_device",
        lambda registry, device_id, include_disabled_entities=False: [],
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

    removed = await sweep_stale_devices(
        object(),
        SimpleNamespace(entry_id="entry"),
        coordinator,
    )

    assert removed == 1
    assert registry.removed == ["charger_gone"]


@pytest.mark.asyncio
async def test_sweep_keeps_a_device_with_a_live_entity(monkeypatch):
    """A stale charger that still has an entity must not be deleted (#1547)."""

    class Registry:
        def __init__(self, devices):
            self.devices = devices
            self.removed = []

        def async_remove_device(self, device_id):
            self.removed.append(device_id)

    # HA's DeviceEntry has no reliable entities field; the entity registry is
    # the source of truth for what is still live.
    registry = Registry([_device("charger_old", "charger_gone")])
    monkeypatch.setattr(
        "custom_components.solar_energy_management.utils.device_sweep.dr.async_get",
        lambda hass: registry,
    )
    monkeypatch.setattr(
        "custom_components.solar_energy_management.utils.device_sweep"
        ".dr.async_entries_for_config_entry",
        lambda registry, entry_id: registry.devices,
    )
    entries = {"charger_old": [{"entity_id": "sensor.live"}]}
    monkeypatch.setattr(
        "custom_components.solar_energy_management.utils.device_sweep.er.async_get",
        lambda hass: None,
    )
    monkeypatch.setattr(
        "custom_components.solar_energy_management.utils.device_sweep.er.async_entries_for_device",
        lambda registry, device_id, include_disabled_entities=False: entries.get(device_id, []),
    )
    coordinator = SimpleNamespace(
        config={"ev_chargers": []},
        _sensor_reader=SimpleNamespace(
            _energy_dashboard_config=SimpleNamespace(
                battery_power_list=[],
                battery_power_pairs=[],
            ),
        ),
    )

    removed = await sweep_stale_devices(
        object(),
        SimpleNamespace(entry_id="entry"),
        coordinator,
    )

    assert removed == 0
    assert registry.removed == []


def test_the_battery_the_inverter_and_sem_are_never_removed():
    """(#1547) Empty or not, with no battery slot active: the Battery device
    is ``battery`` exactly, not a pack ``battery_b<N>`` that left."""
    devices = [
        _device("battery", "battery"),
        _device("inverter", "inverter"),
        _device("sem", "sem"),
        _device("pack", "battery_b1"),
    ]

    assert stale_device_ids(
        devices, active_charger_ids=set(), active_battery_ids=set(),
    ) == {"pack"}


def test_a_kept_identifier_keeps_the_device_whatever_else_it_carries():
    device = SimpleNamespace(
        id="both",
        identifiers={(DOMAIN, "charger_gone"), (DOMAIN, "battery")},
        entities={},
    )

    assert stale_device_ids(
        [device], active_charger_ids=set(), active_battery_ids=set(),
    ) == set()
