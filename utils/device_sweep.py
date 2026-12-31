"""Remove SEM devices that no longer have anything to show.

Home Assistant keeps a device entry when the last entity using it is
removed: the device is not garbage, it may be shared or renamed by a user.
But a SEM device built for a charger, battery or heat pump that left the
configuration (and therefore leaves the registry with no entities) is only
a leftover.

The sweep runs once per entry, after every platform has reported the keys
it built and after :mod:`entity_sweep` removed the stale entities. It
therefore only touches a device with **zero** entities, so a device that is
still in use is never deleted, and it only touches devices this config entry
created and owns.
"""

from __future__ import annotations

from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er

from ..const import DOMAIN
from ..ha_energy_reader import battery_units

#: Devices that are never removed here: SEM itself, the Inverter and the
#: Battery (the one battery, or the totals of several). Exact names: a pack
#: of several is ``battery_b<N>`` and does leave with its slot.
_KEPT_IDENTIFIERS = frozenset({"sem", "inverter", "battery"})


def _active_charger_ids(config: dict[str, Any]) -> set[str]:
    """The ids the current ``ev_chargers`` list owns (positional fallback)."""
    chargers = config.get("ev_chargers") or []
    return {
        str(c.get("id") or (f"ev_charger_{i}" if i else "ev_charger"))
        for i, c in enumerate(chargers)
    }


def _active_battery_ids(config: dict[str, Any]) -> set[str]:
    """The battery slots the Energy Dashboard currently reports.

    Per-battery SEM entities are only built for a multi-battery install, so
    one battery means no ``battery_b*`` device at all; a leftover from an
    older multi-battery config is then stale.
    """
    reader = config.get("_sensor_reader")
    energy_config = getattr(reader, "_energy_dashboard_config", None)
    units = battery_units(energy_config) if reader is not None else []
    if len(units) <= 1:
        return set()
    return {f"b{i + 1}" for i in range(len(units))}


def stale_device_ids(
    devices: list[Any],
    active_charger_ids: set[str],
    active_battery_ids: set[str],
) -> set[str]:
    """Return the ids of SEM devices with no entities that left the config.

    A device is stale when *any* of its SEM identifiers names a charger or
    battery slot that is not configured, or a heat pump. The main ``sem`` identifier is
    deliberately not removable: it is the fallback device for entities that
    are not owned by a charger or battery. The Inverter and the Battery
    device are not removed here either: they also carry core entities that
    are not in the active lists, and deleting them would take those
    entities with them (#1547).
    """
    stale: set[str] = set()
    for device in devices:
        if getattr(device, "entities", None):
            # Still in use. entity_sweep removes the last stale entity first,
            # so a device that should be gone normally lands here with zero.
            continue
        values = [
            str(identifier[1])
            for identifier in getattr(device, "identifiers", ()) or ()
            if isinstance(identifier, tuple) and len(identifier) == 2
            and identifier[0] == DOMAIN
        ]
        if any(value in _KEPT_IDENTIFIERS for value in values):
            # These devices own core entities that are not in the active
            # charger/battery lists. Deleting one would delete the device
            # those entities live on (#1547).
            continue
        for value in values:
            if value.startswith("charger_"):
                gone = value[len("charger_"):] not in active_charger_ids
            elif value.startswith("battery_"):
                gone = value[len("battery_"):] not in active_battery_ids
            elif value.startswith("heat_pump_"):
                # A heat pump with nothing on it is always a leftover: a
                # configured primary unit has entities, and a further unit
                # has one only while it is on its own tariff.
                gone = True
            else:
                continue
            if gone:
                stale.add(device.id)
                break
    return stale


async def sweep_stale_devices(
    hass: HomeAssistant,
    entry: Any,
    coordinator: Any,
) -> int:
    """Remove stale SEM devices for ``entry`` and return the number removed."""
    config = dict(getattr(coordinator, "config", None) or {})
    # The sensor reader is not a config option; keep it out of the dict but
    # pass the live handle so the battery count matches what the platforms
    # just built.
    config["_sensor_reader"] = getattr(coordinator, "_sensor_reader", None)
    active_chargers = _active_charger_ids(config)
    active_batteries = _active_battery_ids(config)

    registry = dr.async_get(hass)
    devices = dr.async_entries_for_config_entry(registry, entry.entry_id)
    # HA DeviceEntry has no reliable entities field. Count through the entity
    # registry so a live battery/charger is never deleted just because its
    # device object looks empty (#1547).
    entity_registry = er.async_get(hass)
    devices = [
        device
        for device in devices
        if not er.async_entries_for_device(
            entity_registry, device.id, include_disabled_entities=True
        )
    ]
    stale = stale_device_ids(devices, active_chargers, active_batteries)
    for device_id in stale:
        registry.async_remove_device(device_id)
    return len(stale)
