"""Device grouping for SEM entities."""

from __future__ import annotations

import re
from typing import Any, cast

from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo

from ..const import DOMAIN
from ..coordinator.coordinator import SEM_MAKER
from .device_names import charger_display_name
from .translate import get_text


_BATTERY_KEY = re.compile(r"^battery_(?P<id>b\d+)_")
_INVERTER_PREFIXES = ("solar_", "inverter_", "pv_")


def _configured_chargers(coordinator: Any) -> list[dict[str, Any]]:
    """Return the charger's current configuration, tolerating minimal test doubles."""
    config = getattr(coordinator, "config", None) or {}
    return config.get("ev_chargers") or []


def _charger_id(charger: dict[str, Any], index: int) -> str:
    """The platform's charger id, including its positional fallback."""
    return str(charger.get("id") or (f"ev_charger_{index}" if index else "ev_charger"))


def _charger_for_key(
    chargers: list[dict[str, Any]], key: str,
) -> tuple[dict[str, Any], int] | None:
    """Return the configured charger and its position for a charger entity key.

    The id must match on the ``charger_<id>_`` boundary. When several ids
    could match (``ev_charger`` and ``ev_charger_1``), the longest id wins;
    otherwise ``ev_charger_1`` would fall under ``ev_charger``.
    """
    matches = [
        (index, charger) for index, charger in enumerate(chargers)
        if key.startswith(f"charger_{_charger_id(charger, index)}_")
    ]
    if not matches:
        return None
    index, charger = max(matches, key=lambda item: len(_charger_id(item[1], item[0])))
    return charger, index


def charger_id_for_key(coordinator: Any, key: str) -> str | None:
    """Return the charger id a key belongs to, or None."""
    match = _charger_for_key(_configured_chargers(coordinator), key)
    return _charger_id(match[0], match[1]) if match is not None else None


def battery_id_for_key(coordinator: Any, key: str) -> str | None:
    """Return the battery id a key belongs to, or None."""
    match = _BATTERY_KEY.match(key)
    return match.group("id") if match else None


def _localized_text(coordinator: Any, key: str, default: str) -> str:
    """A device name from the dashboard translations, with an English fallback.

    Device names are not entity names, so Home Assistant does not translate
    them; the integration picks the language from the config entry. A bare
    stub in tests has no config, so it keeps the English default.
    """
    hass = getattr(coordinator, "hass", None)
    if hass is None or getattr(hass, "config", None) is None:
        return default
    return get_text(cast(HomeAssistant, hass), key, default)


def device_info_for_key(
    coordinator: Any,
    key: str,
    *,
    charger_id: str | None = None,
    battery_id: str | None = None,
) -> DeviceInfo:
    """Return the HA device that owns a SEM entity key.

    ``charger_id`` / ``battery_id`` are passed by the platform loop that
    built the entity, so key prefixes never have to be guessed. They are
    optional for callers (and tests) that only have a key.
    """
    key = str(key)
    chargers = _configured_chargers(coordinator)
    if charger_id is not None:
        charger = next(
            (c for i, c in enumerate(chargers)
             if _charger_id(c, i) == charger_id),
            None,
        )
        if charger is None:
            # A stale entity after a config edit: keep it on a stable
            # charger device rather than falling through to the main SEM.
            return DeviceInfo(
                identifiers={(DOMAIN, f"charger_{charger_id}")},
                name=charger_display_name(coordinator.hass, {}, 0),
                manufacturer=SEM_MAKER,
                model="EV Charger",
                entry_type=DeviceEntryType.SERVICE,
            )
        index = next(i for i, c in enumerate(chargers) if _charger_id(c, i) == charger_id)
        name = charger_display_name(coordinator.hass, charger, index)
        return DeviceInfo(
            identifiers={(DOMAIN, f"charger_{charger_id}")},
            name=name,
            manufacturer=SEM_MAKER,
            model="EV Charger",
            entry_type=DeviceEntryType.SERVICE,
        )

    charger_match = _charger_for_key(chargers, key)
    if charger_match is not None:
        charger_cfg, index = charger_match
        charger_id = _charger_id(charger_cfg, index)
        name = charger_display_name(coordinator.hass, charger_cfg, index)
        return DeviceInfo(
            identifiers={(DOMAIN, f"charger_{charger_id}")},
            name=name,
            manufacturer=SEM_MAKER,
            model="EV Charger",
            entry_type=DeviceEntryType.SERVICE,
        )

    if battery_id is not None:
        return DeviceInfo(
            identifiers={(DOMAIN, f"battery_{battery_id}")},
            name=f"{_localized_text(coordinator, 'battery', 'Battery')} "
            f"{int(battery_id[1:])}",
            manufacturer=SEM_MAKER,
            model="Battery",
            entry_type=DeviceEntryType.SERVICE,
        )

    battery = _BATTERY_KEY.match(key)
    if battery:
        battery_id = battery.group("id")
        number = int(battery_id[1:])
        return DeviceInfo(
            identifiers={(DOMAIN, f"battery_{battery_id}")},
            name=f"{_localized_text(coordinator, 'battery', 'Battery')} {number}",
            manufacturer=SEM_MAKER,
            model="Battery",
            entry_type=DeviceEntryType.SERVICE,
        )

    if key.startswith(_INVERTER_PREFIXES):
        return DeviceInfo(
            identifiers={(DOMAIN, "inverter")},
            name=_localized_text(coordinator, "inverter", "Inverter"),
            manufacturer=SEM_MAKER,
            model="Solar Inverter",
            entry_type=DeviceEntryType.SERVICE,
        )

    dev_info: DeviceInfo = coordinator.device_info
    return dev_info
