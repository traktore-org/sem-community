"""Device grouping for SEM entities."""

from __future__ import annotations

import re
from typing import Any, cast

from homeassistant.core import HomeAssistant
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo

from ..const import DOMAIN
from ..coordinator.coordinator import SEM_MAKER
from .device_names import charger_display_name
from .translate import get_text


_BATTERY_KEY = re.compile(r"^battery_(?P<id>b\d+)_")
#: (#1547) What the inverter itself reports: its power, its temperature,
#: whether it produces, and each PV string. A fixed list, never a prefix:
#: ``solar_charging_status`` is the car's state and SEM's own PV analyses
#: (health, yield against the forecast) stay on the SEM device.
_INVERTER_KEYS = frozenset({"solar_power", "inverter_temperature", "solar_active"})
_PV_STRING_KEY = re.compile(r"^pv_string_[a-z0-9]+_(?:power|daily_energy)$")
#: (#1547) What the battery reports and its own settings. A fixed list too:
#: SEM's battery strategy (zones, holds, the scheduler, savings), the flows
#: between sources and everything about the car's battery stay on the SEM
#: device. With several batteries these are the totals; each pack's own
#: entities (``battery_b<N>_…``) sit on its "Battery N" device.
_BATTERY_KEYS = frozenset({
    # what it reports
    "battery_power", "battery_charge_power", "battery_discharge_power",
    "battery_soc", "battery_status", "battery_temperature",
    "battery_charging", "battery_discharging",
    "battery_session_avg_power",
    # its health
    "battery_cycles_estimated", "battery_health_score",
    "battery_measured_capacity_kwh", "battery_capacity_drift_pct",
    # its energy today
    "daily_battery_charge_energy", "daily_battery_discharge_energy",
    "daily_battery_charge_solar", "daily_battery_charge_grid",
    # its own settings
    "battery_mode", "battery_reserve_soc", "battery_capacity",
    "battery_max_discharge_power", "battery_discharge_limit_caps_charge",
})


def is_inverter_key(key: str) -> bool:
    """Does this entity key belong on the Inverter device?"""
    return key in _INVERTER_KEYS or bool(_PV_STRING_KEY.match(key))


def is_battery_key(key: str) -> bool:
    """Does this entity key belong on the Battery device?"""
    return key in _BATTERY_KEYS


def _sem_area(coordinator: Any) -> str | None:
    """The area the user gave the SEM device, by name. A device made for a
    charger, a battery or the inverter starts there, so entities that move
    off the SEM device on an update keep their room. ``None``: SEM has no
    area, or nobody can be asked (a test double, the very first setup)."""
    hass = getattr(coordinator, "hass", None)
    if not isinstance(hass, HomeAssistant):
        return None
    try:
        entry = getattr(coordinator, "config_entry", None)
        entry_id = getattr(entry, "entry_id", None)
        if not isinstance(entry_id, str):
            return None
        device = dr.async_get(hass).async_get_device_by_identifier(
            (DOMAIN, "sem"), entry_id)
        if device is None or not device.area_id:
            return None
        area = ar.async_get(hass).async_get_area(device.area_id)
        name = getattr(area, "name", None)
        return name if isinstance(name, str) and name else None
    except Exception:  # noqa: BLE001 — no area is no suggestion
        return None


def _device(coordinator: Any, identifier: str, name: str, model: str) -> DeviceInfo:
    """One SEM-made device: a service by the project, in SEM's area."""
    info = DeviceInfo(
        identifiers={(DOMAIN, identifier)},
        name=name,
        manufacturer=SEM_MAKER,
        model=model,
        entry_type=DeviceEntryType.SERVICE,
    )
    area = _sem_area(coordinator)
    if area:
        info["suggested_area"] = area
    return info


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
            return _device(coordinator, f"charger_{charger_id}", charger_display_name(coordinator.hass, {}, 0), "EV Charger")
        index = next(i for i, c in enumerate(chargers) if _charger_id(c, i) == charger_id)
        name = charger_display_name(coordinator.hass, charger, index)
        return _device(coordinator, f"charger_{charger_id}", name, "EV Charger")

    charger_match = _charger_for_key(chargers, key)
    if charger_match is not None:
        charger_cfg, index = charger_match
        charger_id = _charger_id(charger_cfg, index)
        name = charger_display_name(coordinator.hass, charger_cfg, index)
        return _device(coordinator, f"charger_{charger_id}", name, "EV Charger")

    if battery_id is not None:
        return _device(coordinator, f"battery_{battery_id}", f"{_localized_text(coordinator, 'battery', 'Battery')} " f"{int(battery_id[1:])}", "Battery")

    battery = _BATTERY_KEY.match(key)
    if battery:
        battery_id = battery.group("id")
        number = int(battery_id[1:])
        return _device(coordinator, f"battery_{battery_id}", f"{_localized_text(coordinator, 'battery', 'Battery')} {number}", "Battery")

    if is_battery_key(key):
        return _device(coordinator, "battery", _localized_text(coordinator, "battery", "Battery"), "Battery")

    if is_inverter_key(key):
        return _device(coordinator, "inverter", _localized_text(coordinator, "inverter", "Inverter"), "Solar Inverter")

    dev_info: DeviceInfo = coordinator.device_info
    return dev_info
