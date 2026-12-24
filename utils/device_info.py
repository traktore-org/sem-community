"""Device grouping for SEM entities."""

from __future__ import annotations

import re
from typing import Any

from homeassistant.helpers.device_registry import DeviceInfo

from ..const import DOMAIN
from .device_names import charger_display_name


_BATTERY_KEY = re.compile(r"^battery_(?P<id>b\d+)_")


def device_info_for_key(coordinator: Any, key: str) -> DeviceInfo:
    """Return the HA device that owns a SEM entity key."""
    key = str(key)
    chargers = (getattr(coordinator, "config", None) or {}).get("ev_chargers") or []
    charger_cfg = next(
        (
            c for c in chargers
            if key.startswith(f"charger_{c.get('id')}_")
        ),
        None,
    )
    if charger_cfg is not None:
        charger_id = str(charger_cfg.get("id"))
        index = next(
            (i for i, c in enumerate(chargers) if str(c.get("id")) == charger_id),
            0,
        )
        name = charger_display_name(coordinator.hass, charger_cfg, index)
        return DeviceInfo(
            identifiers={(DOMAIN, f"charger_{charger_id}")},
            name=name,
            manufacturer="SEM",
            model="EV Charger",
        )

    battery = _BATTERY_KEY.match(key)
    if battery:
        battery_id = battery.group("id")
        number = battery_id[1:]
        return DeviceInfo(
            identifiers={(DOMAIN, f"battery_{battery_id}")},
            name=f"Battery {number}",
            manufacturer="SEM",
            model="Battery",
        )

    if key.startswith(("solar_", "grid_", "inverter_", "pv_")):
        return DeviceInfo(
            identifiers={(DOMAIN, "inverter")},
            name="Inverter",
            manufacturer="SEM",
            model="Solar Inverter",
        )

    return coordinator.device_info
