"""(#1602) Home Assistant's Energy settings, in either of their two layouts.

Home Assistant 2027.1 stores its Energy settings in storage version 2:

* ``energy_sources`` is ``sources``. A source names its ``resource`` and
  its ``type`` (``electricity`` + ``storage`` was ``battery``), and its
  ``power_config`` is ``rate_config``.
* The four ``device_consumption*`` lists are one ``devices`` list. Each
  device names its ``resource``.

SEM reads and writes the layout from before (storage version 1). These
helpers turn version 2 into version 1 to read it, and turn SEM's version 1
update back into version 2 to write it. The two tables are Home
Assistant's own (``homeassistant/components/energy/const.py``, 2027.1); a
source with no version 1 form (a resource added later) is left out of the
version 1 view and kept as it is on a write.
"""
from __future__ import annotations

from typing import Any, Dict, List, Mapping, Optional, Tuple

#: version 1 ``type`` → version 2 (``resource``, ``type``)
LEGACY_SOURCE_TYPES: Dict[str, Tuple[str, str]] = {
    "grid": ("electricity", "meter"),
    "solar": ("electricity", "production"),
    "battery": ("electricity", "storage"),
    "home": ("electricity", "home"),
    "gas": ("gas", "meter"),
    "water": ("water", "meter"),
    "heat": ("heat", "meter"),
}
#: version 1 device list → the ``resource`` of its devices in version 2
LEGACY_DEVICE_KEYS: Dict[str, str] = {
    "device_consumption": "electricity",
    "device_consumption_gas": "gas",
    "device_consumption_water": "water",
    "device_consumption_heat": "heat",
}
_TO_LEGACY_TYPE: Dict[Tuple[Any, Any], str] = {
    pair: legacy for legacy, pair in LEGACY_SOURCE_TYPES.items()}

SOURCES = "sources"
DEVICES = "devices"
LEGACY_SOURCES = "energy_sources"
LEGACY_DEVICES = "device_consumption"


class LayoutError(ValueError):
    """Settings in a layout SEM does not know."""

    def __init__(self) -> None:
        super().__init__("unrecognised Energy Dashboard layout")


def is_v2(prefs: Any) -> bool:
    """Settings in the layout of Home Assistant 2027.1 (storage version 2).

    An answer that carries both layouts (the ``energy/get_prefs`` command
    sends the old keys too) is read by its old keys."""
    return (isinstance(prefs, Mapping) and SOURCES in prefs
            and LEGACY_SOURCES not in prefs)


def source_to_legacy(source: Any) -> Optional[Dict[str, Any]]:
    """A version 2 source in version 1, or None when it has no such form."""
    if not isinstance(source, Mapping):
        return None
    legacy_type = _TO_LEGACY_TYPE.get((source.get("resource"), source.get("type")))
    if legacy_type is None:
        return None
    legacy = {key: value for key, value in source.items() if key != "resource"}
    legacy["type"] = legacy_type
    if "rate_config" in legacy:
        legacy["power_config"] = legacy.pop("rate_config")
    return legacy


def source_from_legacy(source: Mapping[str, Any]) -> Dict[str, Any]:
    """A version 1 source in version 2. Raises ``LayoutError`` on a type
    version 1 did not have."""
    legacy_type = source.get("type")
    pair = (LEGACY_SOURCE_TYPES.get(legacy_type)
            if isinstance(legacy_type, str) else None)
    if pair is None:
        raise LayoutError()
    migrated = {**source, "resource": pair[0], "type": pair[1]}
    if "power_config" in migrated:
        migrated["rate_config"] = migrated.pop("power_config")
    return migrated


def _v2_lists(prefs: Mapping[str, Any]) -> Tuple[List[Any], List[Any]]:
    """The two lists. An entry without its resource (or a source without its
    type) is damage, not a source SEM may leave out: it raises, so a damaged
    battery reads as "could not read", never as "no battery" (#923)."""
    sources = prefs.get(SOURCES)
    devices = prefs.get(DEVICES, [])
    if not isinstance(sources, list) or not isinstance(devices, list):
        raise LayoutError()
    for source in sources:
        if not (isinstance(source, Mapping)
                and isinstance(source.get("resource"), str)
                and isinstance(source.get("type"), str)):
            raise LayoutError()
    for device in devices:
        if not (isinstance(device, Mapping)
                and isinstance(device.get("resource"), str)):
            raise LayoutError()
    return sources, devices


def legacy_prefs(prefs: Any) -> Any:
    """``prefs`` in version 1. Anything else comes back as it is.

    Raises ``LayoutError`` when version 2 settings do not hold lists."""
    if not is_v2(prefs):
        return prefs
    sources, devices = _v2_lists(prefs)
    out: Dict[str, Any] = {
        LEGACY_SOURCES: [legacy for source in sources
                         if (legacy := source_to_legacy(source)) is not None],
    }
    for key, resource in LEGACY_DEVICE_KEYS.items():
        out[key] = [
            {k: v for k, v in device.items() if k != "resource"}
            for device in devices
            if isinstance(device, Mapping) and device.get("resource") == resource
        ]
    return out


def _has_legacy_form(source: Any) -> bool:
    return source_to_legacy(source) is not None


def _is_electricity_device(device: Any) -> bool:
    return isinstance(device, Mapping) and device.get("resource") == "electricity"


def _merge(current: List[Any], new: List[Dict[str, Any]], touched: set[int],
           mine: Any, to_v2: Any) -> Tuple[List[Any], Dict[int, int]]:
    """``current`` (version 2) with the version 1 list ``new`` put back.

    The k-th entry of ``current`` that ``mine`` picks is the k-th entry of
    ``new``: SEM changes an entry in its place or adds one at the end. An
    entry SEM did not touch stays the very object that was stored; every
    other entry keeps its place. Returns the list and, per version 1 index,
    its version 2 index."""
    out: List[Any] = []
    places: Dict[int, int] = {}
    k = 0
    for entry in current:
        if not mine(entry):
            out.append(entry)
            continue
        if k >= len(new):
            raise LayoutError()          # an entry went missing: not SEM's update
        places[k] = len(out)
        out.append(to_v2(new[k]) if k in touched else entry)
        k += 1
    for extra in new[k:]:
        places[k] = len(out)
        out.append(to_v2(extra))
        k += 1
    return out, places


def update_to_v2(
    update: Mapping[str, List[Dict[str, Any]]],
    where: Mapping[str, Tuple[str, int]],
    current: Mapping[str, Any],
) -> Tuple[Dict[str, List[Any]], Dict[str, Tuple[str, int]]]:
    """SEM's version 1 ``update`` for the version 2 settings ``current``.

    ``update`` holds the version 1 lists SEM changed (``energy_sources``,
    ``device_consumption``); ``where`` says per item which list and index
    it changed or added. Returns the version 2 update and its ``where``.
    Raises ``LayoutError`` on a list it cannot put back."""
    sources, devices = _v2_lists(current)
    out: Dict[str, List[Any]] = {}
    places: Dict[str, Dict[int, int]] = {}
    for name in update:
        if name not in (LEGACY_SOURCES, LEGACY_DEVICES):
            raise LayoutError()
    touched = {name: {i for (n, i) in where.values() if n == name}
               for name in (LEGACY_SOURCES, LEGACY_DEVICES)}
    if LEGACY_SOURCES in update:
        out[SOURCES], places[LEGACY_SOURCES] = _merge(
            sources, list(update[LEGACY_SOURCES]), touched[LEGACY_SOURCES],
            _has_legacy_form, source_from_legacy)
    if LEGACY_DEVICES in update:
        out[DEVICES], places[LEGACY_DEVICES] = _merge(
            devices, list(update[LEGACY_DEVICES]), touched[LEGACY_DEVICES],
            _is_electricity_device,
            lambda device: {"resource": "electricity", **device})
    new_where: Dict[str, Tuple[str, int]] = {}
    for item, (name, index) in where.items():
        if name not in places or index not in places[name]:
            raise LayoutError()
        new_where[item] = (SOURCES if name == LEGACY_SOURCES else DEVICES,
                           places[name][index])
    return out, new_where
