"""Device grouping for SEM entities."""

from __future__ import annotations

import re
from typing import Any

from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo

from ..const import DOMAIN
from .device_names import charger_display_name
from ..coordinator.coordinator import SEM_MAKER


_BATTERY_KEY = re.compile(r"^battery_(?P<id>b\d+)_")
_INVERTER_PREFIXES = ("solar_", "grid_", "inverter_", "pv_")


def _configured_chargers(coordinator: Any) -> list[dict[str, Any]]:
    """Return the charger's current configuration, tolerating minimal test doubles."""
    config = getattr(coordinator, "config", None) or {}
    return config.get("ev_chargers") or []


def _charger_for_key(chargers: list[dict[str, Any]], key: str) -> tuple[dict[str, Any], int] | None:
    """Return the configured charger and its position for a charger entity key."""
    for index, charger in enumerate(chargers):
        charger_id = charger.get("id") or (f"ev_charger_{index}" if index > 0 else "ev_charger")
        if key.startswith(f"charger_{charger_id}_"):
            return charger, index
    return None


def device_info_for_key(coordinator: Any, key: str) -> DeviceInfo:
    """Return the HA device that owns a SEM entity key."""
    key = str(key)
    chargers = _configured_chargers(coordinator)
    charger_match = _charger_for_key(chargers, key)
    if charger_match is not None:
        charger_cfg, index = charger_match
        charger_id = charger_cfg.get("id") or (f"ev_charger_{index}" if index > 0 else "ev_charger")
        name = charger_display_name(coordinator.hass, charger_cfg, index)
        return DeviceInfo(
            identifiers={(DOMAIN, f"charger_{charger_id}")},
            name=name,
            manufacturer=SEM_MAKER,
            model="EV Charger",
            entry_type=DeviceEntryType.SERVICE,
        )

    battery = _BATTERY_KEY.match(key)
    if battery:
        battery_id = battery.group("id")
        number = int(battery_id[1:])
        return DeviceInfo(
            identifiers={(DOMAIN, f"battery_{battery_id}")},
            name=f"Battery {number}",
            manufacturer=SEM_MAKER,
            model="Battery",
            entry_type=DeviceEntryType.SERVICE,
        )

    if key.startswith(_INVERTER_PREFIXES):
        return DeviceInfo(
            identifiers={(DOMAIN, "inverter")},
            name="Inverter",
            manufacturer=SEM_MAKER,
            model="Solar Inverter",
            entry_type=DeviceEntryType.SERVICE,
        )

    dev_info: DeviceInfo = coordinator.device_info
    return dev_info
