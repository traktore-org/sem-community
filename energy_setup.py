"""(#1526) Add what the user set in SEM to Home Assistant's Energy settings.

Home Assistant measures, SEM decides. This module compares the sensors the
user picked in SEM with Home Assistant's Energy settings and offers to add
what is missing there.

Two doors:

* ``async_energy_setup_gaps`` lists what is missing. It writes nothing.
* ``async_apply_energy_setup`` adds the named items, after the user said yes.

Rules:

* Only add. An entry the user made is never changed or removed, and a field
  that holds a value is never written over.
* Never a second solar, grid or battery entry beside one that exists.
* Only picks. A sensor is offered when the user picked it in SEM, or when
  it is a counter SEM saved from the Energy settings. A sensor SEM found by
  a name or by a device is a guess and is not offered: once in the Energy
  settings, SEM would read it back as the user's own choice.
* One exception, for a device entry only: the kWh counter SEM's own device
  reading found on the charger's Home Assistant device. It is a real counter,
  so it comes before a new helper. It must be the device's total: enabled,
  not a session counter, and the only such counter on the device. With two
  that fit SEM cannot say which, and a counter is made instead. The item is marked ``source: "found"``
  and the user checks it before saying yes. Solar, grid and battery stay
  picks only.
* A sensor an entry already holds, in any field, is never offered again,
  and no sensor is offered to two entries.
* A field is added to a battery only when the Energy settings hold one
  battery and SEM reads one: with two, SEM's one pick cannot say whose it is.
* The battery size SEM starts every home with (the default) is no pick. A
  new battery entry never carries a size; a size is always its own item.
* A power sensor is written only where its direction is certain: solar, a
  device, or a grid read as an import and an export sensor.
* A source with only a power sensor gets its kWh counter from Home
  Assistant's own Integral helper: one per sensor, used again when it
  exists. A sensor that reads both directions in one number cannot be
  counted that way and is reported as ``not_possible``.
* Everything is checked before a helper is made, and written in one update.
"""
from __future__ import annotations

import asyncio
import importlib
import logging
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple, TYPE_CHECKING, cast
from collections.abc import Mapping

from homeassistant.core import HomeAssistant, valid_entity_id
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import (
    HomeAssistantError,
    ServiceValidationError,
    Unauthorized,
)
from homeassistant.helpers import entity_registry as er

from . import energy_layout
from .consts.core import DOMAIN
from .coordinator.home_battery_size import picked_size as _picked_size
from .coordinator.units import is_power_unit

if TYPE_CHECKING:
    from homeassistant.components.energy.data import EnergyManager

_LOGGER = logging.getLogger(__name__)

READY = "ready"
NEEDS_COUNTER = "needs_counter"
NOT_POSSIBLE = "not_possible"

#: Where an item's sensors come from: the user set them, or (a device's kWh
#: counter only) SEM found it on the device.
SOURCE_SET = "set"
SOURCE_FOUND = "found"
#: the role a charger's kWh counter is stored under
_CHARGER_COUNTER_ROLE = "ev_total_energy_sensor"
#: the role of a charger's session counter: never the device's total
_CHARGER_SESSION_ROLE = "ev_session_energy_sensor"

SOURCE_KINDS = ("solar", "grid", "battery")
FIELD_KINDS = ("battery_soc", "battery_capacity", "power_sensor")
DEVICE_KIND = "device"

# The lists of the Energy settings as SEM reads them: the layout from before
# Home Assistant 2027.1. Settings stored in its new layout are read through
# ``energy_layout`` and written back in that layout (#1602).
_SOURCES = energy_layout.LEGACY_SOURCES
_DEVICES = energy_layout.LEGACY_DEVICES
_DEVICE_LISTS = (_DEVICES, "device_consumption_water", "device_consumption_gas",
                 "device_consumption_heat")

_COUNTER_STATE_CLASSES = ("total", "total_increasing")
_COUNTER_UNITS = ("Wh", "kWh", "MWh")

#: Home Assistant's Integral helper, and the settings that make an energy
#: counter from a power sensor.
_HELPER_DOMAIN = "integration"
_HELPER_SETTINGS: Dict[str, Any] = {
    "method": "left",
    "round": 3,
    "unit_time": "h",
    "max_sub_interval": {"hours": 0, "minutes": 1, "seconds": 0},
}
#: a new helper's sensor is looked for 20 times, this far apart
_SENSOR_WAIT_S = 0.1
#: stands for a counter that is not made yet, while the rest is checked
_PENDING = "sensor.sem_energy_setup_counter_to_make_{n}"

# Names and reasons a user reads. English for now; translated later.
HELPER_NAMES = {
    "solar": "Solar energy (SEM)",
    "grid_import": "Grid import energy (SEM)",
    "grid_export": "Grid export energy (SEM)",
}
HELPER_NAME_DEVICE = "{name} energy (SEM)"

REASON_NO_SOURCE = {
    "solar": "Home Assistant has no solar source yet.",
    "grid": "Home Assistant has no grid source yet.",
    "battery": "Home Assistant has no battery yet.",
}
FROM_SAVED = "{sensor} is the counter SEM saved at its setup."
FROM_HELPER = ("{counter} is the counter Home Assistant's Integral helper "
               "makes from {sensor}, a sensor you picked in SEM.")
FROM_PICK_COUNTED = (
    "Home Assistant needs a kWh counter. You picked the power sensor "
    "{sensor} in SEM; a counter is made from it.")
REASON_NOT_POSSIBLE = (
    "SEM reads {sensor}. It gives both directions in one number, and Home "
    "Assistant needs one kWh counter for each direction.")
REASON_BATTERY_SOC = (
    "The battery in Home Assistant has no charge level sensor. {sensor} is "
    "the one you picked in SEM.")
REASON_BATTERY_CAPACITY = (
    "The battery in Home Assistant has no size. {size} kWh is the size set "
    "in SEM.")
REASON_POWER_SENSOR = (
    "This entry in Home Assistant has no power sensor. {sensor} is the one "
    "you picked in SEM.")
REASON_DEVICE = (
    "{name} is not in Home Assistant's device list. Its sensors are the "
    "ones you set for it in SEM.")
REASON_DEVICE_FOUND = (
    "{name} is not in Home Assistant's device list. SEM found the kWh "
    "counter {counter} on its device. Check that it is the right one.")

_LOCK_KEY = f"{DOMAIN}_energy_setup_lock"


@dataclass(frozen=True)
class Counter:
    """A kWh counter to make: the field it fills and the sensor it counts."""

    field: str
    sensor: str
    name: str


@dataclass(frozen=True)
class Gap:
    """One thing the user set in SEM that the Energy settings do not hold."""

    id: str
    kind: str
    status: str
    reason: str
    #: The fields that would be written. A new entry for a source or device
    #: kind, the added fields for the other kinds.
    writes: Dict[str, Any] = field(default_factory=dict)
    #: The counters to make first (``needs_counter``).
    counters: Tuple[Counter, ...] = ()
    #: The existing entry a field is added to: list, type, field and value
    #: it is found by. None for a new entry.
    target: Optional[Dict[str, Any]] = None
    #: The power sensor that cannot be counted (``not_possible``).
    sensor: Optional[str] = None
    #: ``set``: the user's own sensors. ``found``: the kWh counter is one
    #: SEM found on the device (a device entry only).
    source: str = SOURCE_SET

    def as_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "kind": self.kind,
            "status": self.status,
            "source": self.source,
            "reason": self.reason,
            "writes": dict(self.writes),
            "needs_counter": [
                {"field": c.field, "sensor": c.sensor, "name": c.name}
                for c in self.counters],
            "target": dict(self.target) if self.target else None,
            "sensor": self.sensor,
        }


class _Stale(Exception):
    """The Energy settings no longer fit a gap."""

    def __init__(self, gap_id: str) -> None:
        super().__init__(gap_id)
        self.gap_id = gap_id


# ───────────────────────── what an entity is ─────────────────────────

def _entity(value: Any) -> Optional[str]:
    """``value`` as an entity id, or None."""
    if not isinstance(value, str):
        return None
    value = value.strip()
    return value if value and valid_entity_id(value) else None


def _unit_and_class(hass: HomeAssistant, entity_id: str) -> Tuple[Any, Any, bool]:
    """Unit, state class and "is SEM's own" of an entity: from its state,
    else from the registry (a sensor that is not reporting right now)."""
    unit = state_class = None
    state = hass.states.get(entity_id)
    if state is not None:
        unit = state.attributes.get("unit_of_measurement")
        state_class = state.attributes.get("state_class")
    own = False
    try:
        entry = er.async_get(hass).async_get(entity_id)
    except Exception:  # noqa: BLE001 — no registry is "not known there"
        entry = None
    if entry is not None:
        own = entry.platform == DOMAIN
        unit = unit or entry.unit_of_measurement
        caps = entry.capabilities if isinstance(entry.capabilities, dict) else {}
        state_class = state_class or caps.get("state_class")
    return unit, state_class, own


def _is_counter(hass: HomeAssistant, entity_id: Any) -> bool:
    """A kWh counter Home Assistant's Energy settings accept. Never SEM's
    own sensor: Home Assistant measures."""
    eid = _entity(entity_id)
    if eid is None:
        return False
    unit, state_class, own = _unit_and_class(hass, eid)
    return (not own and state_class in _COUNTER_STATE_CLASSES
            and unit in _COUNTER_UNITS)


def _is_power(hass: HomeAssistant, entity_id: Any) -> bool:
    eid = _entity(entity_id)
    if eid is None:
        return False
    unit, _state_class, own = _unit_and_class(hass, eid)
    return not own and isinstance(unit, str) and is_power_unit(unit)


def _exists(hass: HomeAssistant, entity_id: Any) -> bool:
    eid = _entity(entity_id)
    if eid is None:
        return False
    if hass.states.get(eid) is not None:
        return not _unit_and_class(hass, eid)[2]
    try:
        entry = er.async_get(hass).async_get(eid)
    except Exception:  # noqa: BLE001
        return False
    return entry is not None and entry.platform != DOMAIN


def _helper_of(hass: HomeAssistant, sensor: Any) -> Tuple[Any, Optional[str]]:
    """The Integral helper that counts ``sensor`` in hours, and its sensor.

    Found by the source in the helper's own settings, whatever its sensor
    reads right now: a helper whose source sleeps is still that helper.
    ``(None, None)`` when there is none; the sensor is None while the
    helper has not made it yet."""
    if not isinstance(sensor, str) or not sensor:
        return None, None
    registry = er.async_get(hass)
    first = None
    for helper in hass.config_entries.async_entries(_HELPER_DOMAIN):
        options: Mapping[str, Any]
        options = helper.options or cast("dict[str, Any]", {})
        if options.get("source") != sensor or options.get("unit_time") != "h":
            continue
        for ent in er.async_entries_for_config_entry(registry, helper.entry_id):
            if ent.domain == "sensor":
                return helper, ent.entity_id
        first = first or helper
    return first, None


def _helper_counter(hass: HomeAssistant, sensor: Any) -> Optional[str]:
    return _helper_of(hass, sensor)[1]


# ───────────────────────── what the user set in SEM ─────────────────────────

@dataclass(frozen=True)
class _Battery:
    power: Optional[str] = None
    charge: Optional[str] = None
    discharge: Optional[str] = None
    soc: Optional[str] = None
    capacity: Optional[float] = None


@dataclass(frozen=True)
class _Device:
    name: str
    power: Optional[str] = None
    energy: Optional[str] = None
    #: the kWh counter SEM's device reading found, and the Home Assistant
    #: device it must sit on. Not a pick: offered for a device entry only.
    found_energy: Optional[str] = None
    device_id: Optional[str] = None
    #: the counter SEM reads as one charging session: never the total
    session_energy: Optional[str] = None


@dataclass
class Known:
    """What the user set in SEM, by kind. Entity ids only; nothing checked."""

    solar_power: Optional[str] = None
    solar_energy: Optional[str] = None
    grid_power: Optional[str] = None            # both directions in one
    grid_import_power: Optional[str] = None     # the two-sensor pair
    grid_export_power: Optional[str] = None
    grid_import_energy: Optional[str] = None
    grid_export_energy: Optional[str] = None
    battery: Optional[_Battery] = None
    #: how many batteries SEM reads; a field is added only with one
    battery_count: int = 0
    devices: List[_Device] = field(default_factory=list)


def _batteries_read(ed: Any) -> int:
    """How many batteries SEM reads from the Energy settings."""
    if ed is None:
        return 0
    try:
        from .ha_energy_reader import battery_units
        return len(battery_units(ed))
    except Exception:  # noqa: BLE001 — not known is "not one"
        return 99


def collect_known(entry: Any) -> Known:
    """The user's picks: SEM's config entry, and the loads registered by hand.

    Left out on purpose, because they are found, not picked:
    ``solar_power_sensor`` / ``battery_power_sensor`` as a power sensor to
    write (the setup may save one it found by name), the reader's charge
    level per battery, a power sensor found for a counter, a charger role
    the crawler found, and the heat pump and hot water sensors.

    One found sensor is kept, apart from the picks: the kWh counter the
    crawler found for a charger that has a Home Assistant device
    (``found_energy``). ``_device_gaps`` offers it only when it sits on
    that device."""
    cfg: Dict[str, Any] = {**(getattr(entry, "data", None) or {}),
                           **(getattr(entry, "options", None) or {})}
    coordinator = getattr(entry, "runtime_data", None)

    known = Known(
        solar_power=_entity(cfg.get("solar_production_sensor")),
        solar_energy=_entity(cfg.get("solar_energy_sensor")),
        grid_power=_entity(cfg.get("grid_power_sensor")),
        grid_import_power=_entity(cfg.get("grid_import_power_entity")),
        grid_export_power=_entity(cfg.get("grid_export_power_entity")),
        grid_import_energy=_entity(cfg.get("grid_import_energy_sensor")),
        grid_export_energy=_entity(cfg.get("grid_export_energy_sensor")),
    )

    battery = _Battery(
        # read for the match and for "not possible" only, never written
        power=_entity(cfg.get("battery_power_sensor")),
        charge=_entity(cfg.get("battery_charge_energy_sensor")),
        discharge=_entity(cfg.get("battery_discharge_energy_sensor")),
        soc=_entity(cfg.get("battery_soc_sensor")),
        capacity=_picked_size(cfg.get("battery_capacity_kwh")),
    )
    if battery.power or battery.charge or battery.discharge:
        known.battery = battery
    known.battery_count = max(
        1 if known.battery else 0,
        _batteries_read(getattr(coordinator, "_energy_dashboard_config", None)))

    # A charger: only the roles the user set by hand (a charger with no
    # device has all of its roles set that way).
    refs = cfg.get("ev_charger_refs")
    for ref in refs if isinstance(refs, list) else []:
        if not isinstance(ref, dict):
            continue
        picks = ref.get("overrides")
        picks = picks if isinstance(picks, dict) else {}
        off = set(ref.get("cleared") or ()) | set(ref.get("held") or ())
        settings = ref.get("settings")
        name = (settings.get("name") if isinstance(settings, dict) else None) \
            or ref.get("id") or "Charger"
        found = ref.get("found")
        device_id = ref.get("device_id")
        device_id = device_id if isinstance(device_id, str) and device_id else None
        known.devices.append(_Device(
            name=str(name),
            power=None if "ev_charging_power_sensor" in off
            else _entity(picks.get("ev_charging_power_sensor")),
            energy=None if _CHARGER_COUNTER_ROLE in off
            else _entity(picks.get(_CHARGER_COUNTER_ROLE)),
            # the crawler's counter: only for a charger that is a device,
            # and never a role the user cleared or SEM holds back
            found_energy=None if (
                device_id is None or _CHARGER_COUNTER_ROLE in off
                or not isinstance(found, dict))
            else _entity(found.get(_CHARGER_COUNTER_ROLE)),
            device_id=device_id,
            session_energy=_entity(picks.get(_CHARGER_SESSION_ROLE)) or (
                _entity(found.get(_CHARGER_SESSION_ROLE))
                if isinstance(found, dict) else None)))

    # A load the user registered, with the sensors named in that call.
    registry = getattr(coordinator, "_device_registry", None)
    specs = getattr(registry, "_service_registrations", None)
    for did, spec in specs.items() if isinstance(specs, dict) else []:
        if not isinstance(spec, dict):
            continue
        try:
            mode = registry.control_mode_for(did)  # type: ignore[union-attr]  # a None raises and is caught below
            name = registry.name_for(did, spec.get("name") or did)  # type: ignore[union-attr]  # a None raises and is caught below
        except Exception:  # noqa: BLE001 — a check never breaks on a load
            mode, name = spec.get("control_mode"), spec.get("name") or did
        if mode == "off":
            continue          # watched only: SEM does not drive it
        known.devices.append(_Device(
            name=str(name),
            power=_entity(spec.get("power_entity_id")),
            energy=_entity(spec.get("energy_entity_id"))))
    return known


# ───────────────────────── the gaps ─────────────────────────

def _strings(value: Any) -> Iterable[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from _strings(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            yield from _strings(item)


def held_sensors(prefs: Optional[Dict[str, Any]]) -> Set[str]:
    """Every sensor some entry of the Energy settings holds, in any field."""
    prefs = prefs if isinstance(prefs, dict) else {}
    return {s for name in (_SOURCES, *_DEVICE_LISTS)
            for s in _strings(prefs.get(name) or []) if _entity(s)}


def _sensors_of(gap: Gap) -> Set[str]:
    found = {s for s in _strings(gap.writes) if _entity(s)}
    return found | {c.sensor for c in gap.counters}


def _of_type(sources: Iterable[Any], kind: str) -> List[Dict[str, Any]]:
    return [s for s in sources if isinstance(s, dict) and s.get("type") == kind]


def _empty_grid() -> Dict[str, Any]:
    return {
        "type": "grid",
        "stat_energy_from": None,
        "stat_energy_to": None,
        "stat_cost": None,
        "entity_energy_price": None,
        "number_energy_price": None,
        "stat_compensation": None,
        "entity_energy_price_export": None,
        "number_energy_price_export": None,
    }


def _counter_for(hass: HomeAssistant, saved: Any, power: Optional[str],
                 held: Set[str]) -> Tuple[Optional[str], Optional[str]]:
    """The counter for a source and where it comes from: the one SEM saved,
    else the Integral helper that counts ``power`` already."""
    if _is_counter(hass, saved) and saved not in held:
        return saved, FROM_SAVED.format(sensor=saved)
    made = _helper_counter(hass, power) if power else None
    if made and made not in held:
        return made, FROM_HELPER.format(counter=made, sensor=power)
    return None, None


def _solar_gap(hass: HomeAssistant, known: Known, held: Set[str]) -> Optional[Gap]:
    power = known.solar_power
    if not _is_power(hass, power) or power in held:
        power = None
    counter, origin = _counter_for(hass, known.solar_energy, power, held)
    writes: Dict[str, Any] = {"type": "solar"}
    if counter:
        writes["stat_energy_from"] = counter
    if power:
        writes["stat_rate"] = power
    writes["config_entry_solar_forecast"] = None
    if counter:
        return Gap(id=f"solar:{counter}", kind="solar", status=READY,
                   reason=f"{REASON_NO_SOURCE['solar']} {origin}", writes=writes)
    if power:
        return Gap(
            id=f"solar:{power}", kind="solar", status=NEEDS_COUNTER,
            reason=FROM_PICK_COUNTED.format(sensor=power), writes=writes,
            counters=(Counter("stat_energy_from", power, HELPER_NAMES["solar"]),))
    return None


def _grid_pair(hass: HomeAssistant, known: Known,
               held: Set[str]) -> Optional[Tuple[str, str]]:
    """The import and export power sensors, when the user picked two."""
    imp, exp = known.grid_import_power, known.grid_export_power
    if (_is_power(hass, imp) and _is_power(hass, exp) and imp != exp
            and imp not in held and exp not in held):
        return imp, exp  # type: ignore[return-value]  # _is_power says both are ids
    return None


def _grid_gap(hass: HomeAssistant, known: Known, held: Set[str]) -> Optional[Gap]:
    pair = _grid_pair(hass, known, held)
    writes = _empty_grid()
    if pair:
        writes["power_config"] = {"stat_rate_from": pair[0], "stat_rate_to": pair[1]}
    counters: List[Counter] = []
    imp, origin = _counter_for(
        hass, known.grid_import_energy, pair[0] if pair else None, held)
    exp, _ = _counter_for(
        hass, known.grid_export_energy, pair[1] if pair else None, held)
    if imp is None and pair:
        counters.append(Counter("stat_energy_from", pair[0],
                                HELPER_NAMES["grid_import"]))
    if exp is None and pair:
        counters.append(Counter("stat_energy_to", pair[1],
                                HELPER_NAMES["grid_export"]))
    if imp:
        writes["stat_energy_from"] = imp
    if exp and exp != imp:
        writes["stat_energy_to"] = exp
    if imp or any(c.field == "stat_energy_from" for c in counters):
        anchor = imp or pair[0]  # type: ignore[index]  # without a counter the pair is there
        if counters:
            return Gap(
                id=f"grid:{anchor}", kind="grid", status=NEEDS_COUNTER,
                reason=FROM_PICK_COUNTED.format(
                    sensor=" and ".join(c.sensor for c in counters)),
                writes=writes, counters=tuple(counters))
        return Gap(id=f"grid:{anchor}", kind="grid", status=READY,
                   reason=f"{REASON_NO_SOURCE['grid']} {origin}", writes=writes)
    if _is_power(hass, known.grid_power):
        return Gap(
            id=f"grid:{known.grid_power}", kind="grid", status=NOT_POSSIBLE,
            reason=REASON_NOT_POSSIBLE.format(sensor=known.grid_power),
            sensor=known.grid_power)
    return None


def _battery_gap(hass: HomeAssistant, known: Known, held: Set[str]) -> Optional[Gap]:
    home = known.battery
    if home is None:
        return None
    if (_is_counter(hass, home.charge) and _is_counter(hass, home.discharge)
            and home.charge != home.discharge
            and home.charge not in held and home.discharge not in held):
        # no size here: a size is its own item, and never the default
        writes: Dict[str, Any] = {
            "type": "battery",
            "stat_energy_from": home.discharge,
            "stat_energy_to": home.charge,
        }
        if _exists(hass, home.soc) and home.soc not in held:
            writes["stat_soc"] = home.soc
        return Gap(
            id=f"battery:{home.discharge}", kind="battery", status=READY,
            reason=(f"{REASON_NO_SOURCE['battery']} "
                    f"{home.charge} and {home.discharge} are the counters "
                    "SEM saved at its setup."),
            writes=writes)
    if _is_power(hass, home.power):
        return Gap(
            id=f"battery:{home.power}", kind="battery", status=NOT_POSSIBLE,
            reason=REASON_NOT_POSSIBLE.format(sensor=home.power),
            sensor=home.power)
    return None


def _battery_entry_matches(source: Dict[str, Any], battery: _Battery) -> bool:
    """Is this Energy battery entry the battery SEM reads? By its kWh
    counters, else by its power sensor."""
    counters = {source.get("stat_energy_from"), source.get("stat_energy_to")}
    mine = {battery.charge, battery.discharge}
    if (counters & mine) - {None}:
        return True
    config = source.get("power_config")
    config = config if isinstance(config, dict) else {}
    powers = {source.get("stat_rate"), config.get("stat_rate"),
              config.get("stat_rate_inverted")} - {None}
    return battery.power is not None and battery.power in powers


def _source_anchor(source: Dict[str, Any]) -> Optional[Tuple[str, str]]:
    """The field and value an existing source is found by again."""
    for key in ("stat_energy_from", "stat_energy_to", "stat_rate"):
        value = source.get(key)
        if isinstance(value, str) and value:
            return key, value
    return None


def _target(kind: str, anchor: Tuple[str, str]) -> Dict[str, Any]:
    return {"list": _SOURCES, "type": kind, "field": anchor[0], "value": anchor[1]}


def _battery_field_gaps(hass: HomeAssistant, known: Known, held: Set[str],
                        batteries: List[Dict[str, Any]]) -> List[Gap]:
    """A charge level or a size for THE battery. With two batteries on
    either side SEM's one pick cannot say whose it is: nothing is offered.
    A battery's power sensor is never offered: its direction is learned."""
    home = known.battery
    if home is None or len(batteries) != 1 or known.battery_count != 1:
        return []
    source = batteries[0]
    anchor = _source_anchor(source)
    if anchor is None or not _battery_entry_matches(source, home):
        return []
    gaps: List[Gap] = []
    if (source.get("stat_soc") is None and _exists(hass, home.soc)
            and home.soc not in held):
        gaps.append(Gap(
            id=f"battery_soc:{anchor[1]}={home.soc}", kind="battery_soc",
            status=READY, reason=REASON_BATTERY_SOC.format(sensor=home.soc),
            writes={"stat_soc": home.soc}, target=_target("battery", anchor)))
    if (home.capacity and source.get("capacity") is None
            and source.get("entity_capacity") is None):
        gaps.append(Gap(
            id=f"battery_capacity:{anchor[1]}={home.capacity}",
            kind="battery_capacity", status=READY,
            reason=REASON_BATTERY_CAPACITY.format(size=home.capacity),
            writes={"capacity": home.capacity},
            target=_target("battery", anchor)))
    return gaps


def _solar_power_gaps(hass: HomeAssistant, known: Known, held: Set[str],
                      solars: List[Dict[str, Any]]) -> List[Gap]:
    """The user's solar pick stands for the whole home: it names an entry
    only when there is one, and that one is the counter SEM saved."""
    power = known.solar_power
    if len(solars) != 1 or not _is_power(hass, power) or power in held:
        return []
    source = solars[0]
    counter = source.get("stat_energy_from")
    if (source.get("stat_rate") is not None or not isinstance(counter, str)
            or counter != known.solar_energy):
        return []
    return [Gap(
        id=f"power_sensor:{counter}={power}", kind="power_sensor",
        status=READY, reason=REASON_POWER_SENSOR.format(sensor=power),
        writes={"stat_rate": power},
        target=_target("solar", ("stat_energy_from", counter)))]


def _grid_power_gaps(hass: HomeAssistant, known: Known, held: Set[str],
                     grids: List[Dict[str, Any]]) -> List[Gap]:
    pair = _grid_pair(hass, known, held)
    if pair is None:
        return []
    hits = []
    for source in grids:
        if (known.grid_import_energy
                and source.get("stat_energy_from") == known.grid_import_energy):
            hits.append((source, ("stat_energy_from", known.grid_import_energy)))
        elif (known.grid_export_energy
              and source.get("stat_energy_to") == known.grid_export_energy):
            hits.append((source, ("stat_energy_to", known.grid_export_energy)))
    if len(hits) != 1:
        return []
    source, anchor = hits[0]
    if source.get("stat_rate") is not None or source.get("power_config") is not None:
        return []
    return [Gap(
        id=f"power_sensor:{anchor[1]}={pair[0]}+{pair[1]}", kind="power_sensor",
        status=READY,
        reason=REASON_POWER_SENSOR.format(sensor=f"{pair[0]} and {pair[1]}"),
        writes={"power_config": {"stat_rate_from": pair[0],
                                 "stat_rate_to": pair[1]}},
        target=_target("grid", anchor))]


def _counts_a_part(entry: Any) -> bool:
    """Do the sensor's own words say one session or one interval? Then it
    is not the device's total, whatever its state class says."""
    try:
        from .hardware_detection import (
            _INTERVAL_WINDOW,
            _SESSION_WINDOW,
            _id_segments,
            _key_words,
        )
    except Exception:  # noqa: BLE001 — not known is "not the total"
        return True
    words = set(_id_segments(str(entry.entity_id))) | set(_key_words(entry))
    return bool(words & (_SESSION_WINDOW | _INTERVAL_WINDOW))


def _found_counter(hass: HomeAssistant, device: _Device) -> Optional[str]:
    """The kWh counter SEM found for a device, when it is that device's
    total: an enabled counter on that Home Assistant device, read by SEM as
    the total and not as a session, and the only one there that fits. With
    two that fit, none: a counter is made from the power sensor instead."""
    found = device.found_energy
    if not found or not device.device_id:
        return None
    try:
        # disabled entities are left out: Home Assistant gets no data from one
        on_device = er.async_entries_for_device(
            er.async_get(hass), device.device_id)
    except Exception:  # noqa: BLE001 — no registry is "not on the device"
        return None
    totals = [
        entry.entity_id for entry in on_device
        if entry.domain == "sensor" and not entry.disabled_by
        and entry.entity_id != device.session_energy
        and _is_counter(hass, entry.entity_id) and not _counts_a_part(entry)]
    return found if totals == [found] else None


def _device_gaps(hass: HomeAssistant, known: Known, held: Set[str],
                 listed: List[Any]) -> List[Gap]:
    listed = [d for d in listed if isinstance(d, dict)]
    counters = {d.get("stat_consumption") for d in listed}
    gaps: List[Gap] = []
    for device in known.devices:
        power = device.power if _is_power(hass, device.power) else None
        picked = device.energy if _is_counter(hass, device.energy) else None
        counter = picked or (power and _helper_counter(hass, power))
        source = SOURCE_SET
        if not (counter and counter in counters):
            # No counter the user set: the one found on the device comes
            # before a new helper. A user's own counter always wins.
            found = None if picked else _found_counter(hass, device)
            if found and found in held:
                continue      # listed already, with the device's own counter
            if found and not counter:
                counter, source = found, SOURCE_FOUND
        if counter and counter in counters:
            # listed: only its power sensor may be missing
            entry = next(d for d in listed if d.get("stat_consumption") == counter)
            if power and entry.get("stat_rate") is None and power not in held:
                gaps.append(Gap(
                    id=f"power_sensor:{counter}={power}", kind="power_sensor",
                    status=READY,
                    reason=REASON_POWER_SENSOR.format(sensor=power),
                    writes={"stat_rate": power},
                    target={"list": _DEVICES, "type": None,
                            "field": "stat_consumption", "value": counter}))
            continue
        if (counter in held) or (power in held and not counter):
            continue          # some entry holds it already
        if power in held:
            power = None
        if not (counter or power):
            continue
        writes: Dict[str, Any] = {}
        if counter:
            writes["stat_consumption"] = counter
        if power:
            writes["stat_rate"] = power
        writes["name"] = device.name
        reason = REASON_DEVICE.format(name=device.name)
        if source == SOURCE_FOUND:
            reason = REASON_DEVICE_FOUND.format(name=device.name, counter=counter)
        if counter:
            gaps.append(Gap(id=f"device:{counter}", kind=DEVICE_KIND,
                            status=READY, reason=reason, writes=writes,
                            source=source))
        else:
            gaps.append(Gap(
                id=f"device:{power}", kind=DEVICE_KIND, status=NEEDS_COUNTER,
                reason=f"{reason} {FROM_PICK_COUNTED.format(sensor=power)}",
                writes=writes,
                counters=(Counter("stat_consumption", power,  # type: ignore[arg-type]  # a device without a counter has its power sensor
                                  HELPER_NAME_DEVICE.format(name=device.name)),)))
    return gaps


def compute_gaps(hass: HomeAssistant, prefs: Any,
                 known: Known) -> List[Gap]:
    """What ``known`` holds that ``prefs`` (the Energy settings) do not."""
    prefs = prefs if isinstance(prefs, dict) else {}
    sources = [s for s in prefs.get(_SOURCES) or [] if isinstance(s, dict)]
    held = held_sensors(prefs)
    gaps: List[Gap] = []

    for kind, find, more in (
        ("solar", _solar_gap, _solar_power_gaps),
        ("grid", _grid_gap, _grid_power_gaps),
        ("battery", _battery_gap, _battery_field_gaps),
    ):
        existing = _of_type(sources, kind)
        if existing:
            gaps.extend(more(hass, known, held, existing))
            continue
        gap = find(hass, known, held)
        if gap is not None:
            gaps.append(gap)
    gaps.extend(_device_gaps(hass, known, held, list(prefs.get(_DEVICES) or [])))

    # One id once, and no sensor in two items.
    kept: Dict[str, Gap] = {}
    offered: Set[str] = set()
    for gap in gaps:
        sensors = _sensors_of(gap)
        if gap.id in kept or sensors & offered:
            continue
        offered |= sensors
        kept[gap.id] = gap
    return list(kept.values())


async def _async_manager(hass: HomeAssistant) -> EnergyManager:
    from homeassistant.components.energy.data import async_get_manager
    return await async_get_manager(hass)


def _empty_settings() -> Optional[Dict[str, Any]]:
    """(#1602) What Home Assistant's manager starts from when there are no
    Energy settings yet: 2027.1's empty lists, or None before it. The
    layout of no settings is the layout of the Home Assistant that runs."""
    from homeassistant.components.energy import data as energy_data
    if getattr(energy_data, "STORAGE_VERSION", 1) >= 2:
        return {energy_layout.SOURCES: [], energy_layout.DEVICES: [],
                "fixed_costs": []}
    return None


def _view(data: Any) -> Tuple[Any, bool, Any]:
    """(#1602) The stored Energy settings in the layout SEM reads, whether
    they are stored in Home Assistant 2027.1's layout, and the stored
    settings (the manager's empty start when there are none yet)."""
    if data is None:
        data = _empty_settings()
    try:
        return (energy_layout.legacy_prefs(data), energy_layout.is_v2(data),
                data)
    except energy_layout.LayoutError as err:
        raise HomeAssistantError(
            translation_domain=DOMAIN,
            translation_key="energy_setup_settings_invalid",
            translation_placeholders={"error": str(err)}) from err


async def async_energy_setup_gaps(hass: HomeAssistant, entry: Any) -> List[Gap]:
    """What the user set in SEM that Home Assistant's Energy settings do
    not hold.

    Reads only. Each gap says what would be written, where the sensor comes
    from, and whether it is ``ready``, ``needs_counter`` (a kWh counter is
    made first) or ``not_possible``."""
    manager = await _async_manager(hass)
    return compute_gaps(hass, _view(manager.data)[0], collect_known(entry))


# ───────────────────────── the write ─────────────────────────

def _find(entries: List[Dict[str, Any]], target: Dict[str, Any]) -> List[int]:
    return [
        i for i, e in enumerate(entries)
        if isinstance(e, dict)
        and (target.get("type") is None or e.get("type") == target["type"])
        and e.get(target["field"]) == target["value"]
    ]


def build_update(
    prefs: Any, gaps: Iterable[Gap],
    made: Dict[Tuple[str, str], str],
) -> Tuple[Dict[str, List[Dict[str, Any]]], Dict[str, Tuple[str, int]]]:
    """The new Energy settings: the old ones plus ``gaps``. Pure.

    ``made`` maps (gap id, field) to the counter made for it. Existing
    entries are passed on as they are; an entry that gets a field is a
    copy with that field added. Raises ``_Stale`` when the settings no
    longer fit a gap: nothing is half built.

    Returns the lists that changed, and where each gap's entry is."""
    prefs = prefs if isinstance(prefs, dict) else {}
    lists: Dict[str, List[Dict[str, Any]]] = {
        _SOURCES: list(prefs.get(_SOURCES) or []),
        _DEVICES: list(prefs.get(_DEVICES) or []),
    }
    held = held_sensors(prefs)
    changed: set[str] = set()
    where: Dict[str, Tuple[str, int]] = {}
    for gap in gaps:
        new = dict(gap.writes)
        for counter in gap.counters:
            new[counter.field] = made[(gap.id, counter.field)]
        adds = {s for s in _strings(new) if _entity(s)}
        if adds & held:
            raise _Stale(gap.id)            # an entry holds that sensor now
        held |= adds
        if gap.kind in FIELD_KINDS:
            target = gap.target or {}
            entries = lists[target["list"]]
            hits = _find(entries, target)
            if len(hits) != 1:
                raise _Stale(gap.id)
            if (target.get("type") == "battery"
                    and len(_of_type(entries, "battery")) != 1):
                raise _Stale(gap.id)        # two batteries: whose is it?
            old = entries[hits[0]]
            guard = set(new)
            if "capacity" in guard:
                guard.add("entity_capacity")
            if "power_config" in guard:
                guard.add("stat_rate")
            if any(old.get(key) is not None for key in guard):
                raise _Stale(gap.id)        # a set value is never written over
            entries[hits[0]] = {**old, **new}
            changed.add(target["list"])
            where[gap.id] = (target["list"], hits[0])
            continue
        if gap.kind == DEVICE_KIND:
            entries = lists[_DEVICES]
            # the counter first, like an entry made by hand
            new = {"stat_consumption": new.pop("stat_consumption"), **new}
            name = _DEVICES
        else:
            entries = lists[_SOURCES]
            if _of_type(entries, gap.kind):
                raise _Stale(gap.id)        # never a second one
            name = _SOURCES
        entries.append(new)
        changed.add(name)
        where[gap.id] = (name, len(entries) - 1)
    return {name: lists[name] for name in (_SOURCES, _DEVICES)
            if name in changed}, where


def _rules(v2: bool) -> Tuple[Any, Any]:
    """Home Assistant's own rules for the sources and for one device, in
    the layout its settings are stored in (#1602): 2027.1 keeps the rules
    of its new layout in ``resources``, older versions in ``data``."""
    module = importlib.import_module(
        "homeassistant.components.energy.resources" if v2
        else "homeassistant.components.energy.data")
    return module.ENERGY_SOURCE_SCHEMA, module.DEVICE_CONSUMPTION_SCHEMA


def _stored_lists(v2: bool) -> Tuple[str, ...]:
    """The lists the settings are stored in, and checked by."""
    if v2:
        return (energy_layout.SOURCES, energy_layout.DEVICES)
    return (_SOURCES, *_DEVICE_LISTS)


def _schema_output(lists: Dict[str, Any],
                   v2: bool = False) -> Dict[str, List[Dict[str, Any]]]:
    """Home Assistant's own rules for the Energy settings, and what they
    make of the lists. Its manager does not check what it is given; the
    ``energy/save_prefs`` command does, with these, and stores the output."""
    source_rule, device_rule = _rules(v2)
    sources = energy_layout.SOURCES if v2 else _SOURCES
    devices = (energy_layout.DEVICES,) if v2 else _DEVICE_LISTS
    out: Dict[str, List[Dict[str, Any]]] = {}
    for name, entries in lists.items():
        if name == sources:
            out[name] = source_rule(list(entries))
        elif name in devices:
            out[name] = [device_rule(e) for e in entries]
    return out


def _normalised(
    update: Dict[str, List[Dict[str, Any]]], where: Dict[str, Tuple[str, int]],
    v2: bool = False,
) -> Dict[str, List[Dict[str, Any]]]:
    """``update`` as Home Assistant stores it: the entries SEM adds or adds
    a field to are the schema's output; every other entry is the very
    object that was stored."""
    checked = _schema_output(update, v2)
    touched = set(where.values())
    return {
        name: [checked[name][i] if (name, i) in touched else entry
               for i, entry in enumerate(entries)]
        for name, entries in update.items()
    }


def _to_store(
    update: Dict[str, List[Dict[str, Any]]], where: Dict[str, Tuple[str, int]],
    stored: Any, v2: bool,
) -> Tuple[Dict[str, List[Dict[str, Any]]], Dict[str, Tuple[str, int]]]:
    """(#1602) SEM's update as the store takes it: in the store's layout,
    checked by its rules. Returns the update and where each item is in
    the store. Home Assistant 2027.1's manager takes only its new lists;
    it drops the old ones without a word."""
    if v2:
        update, where = energy_layout.update_to_v2(update, where, stored)
    return _normalised(update, where, v2), where


def _helper_settings(hass: HomeAssistant, counter: Counter) -> Dict[str, Any]:
    settings = {"name": counter.name, "source": counter.sensor, **_HELPER_SETTINGS}
    # W × h is Wh: "k" makes it kWh. A sensor in kW gives kWh as it is.
    if _unit_and_class(hass, counter.sensor)[0] == "W":
        settings["unit_prefix"] = "k"
    return settings


async def _async_counter(hass: HomeAssistant, counter: Counter) -> Dict[str, Any]:
    """The kWh counter for a power sensor: the Integral helper that counts
    it already, else a new one. Its sensor is found by the helper's entry
    id, never by a guessed name."""
    helper, entity_id = _helper_of(hass, counter.sensor)
    created = False
    if helper is None:
        flow = hass.config_entries.flow
        result = await flow.async_init(_HELPER_DOMAIN, context={"source": "user"})
        result = await flow.async_configure(
            result["flow_id"], _helper_settings(hass, counter))
        helper = result.get("result")
        if result.get("type") != FlowResultType.CREATE_ENTRY or helper is None:
            flow_id = result.get("flow_id")
            if flow_id:
                try:
                    flow.async_abort(flow_id)
                except Exception:  # noqa: BLE001 — the flow is gone already
                    pass
            raise RuntimeError(str(
                result.get("errors") or result.get("reason") or result.get("type")))
        created = True
    registry = er.async_get(hass)
    for _ in range(20):
        if entity_id:
            break
        for ent in er.async_entries_for_config_entry(registry, helper.entry_id):
            if ent.domain == "sensor":
                entity_id = ent.entity_id
                break
        else:
            await asyncio.sleep(_SENSOR_WAIT_S)
    return {"entry_id": helper.entry_id, "entity_id": entity_id,
            "sensor": counter.sensor, "name": helper.title, "created": created}


def _plain(issues: Any) -> List[Dict[str, Any]]:
    """One entry's validation issues as plain data."""
    out = []
    for issue in getattr(issues, "issues", {}).values():
        out.append({
            "type": issue.type,
            "affected_entities": sorted(
                ([str(e), d] for e, d in issue.affected_entities),
                key=lambda pair: pair[0]),
            "translation_placeholders": issue.translation_placeholders,
        })
    return out


def _named(helpers: List[Dict[str, Any]]) -> str:
    """The counters that exist now, for an error text."""
    return ", ".join(
        str(h["entity_id"] or h["name"]) for h in helpers if h["created"]) or "–"


def _said(helpers: List[Dict[str, Any]], err: Any = None,
          **more: str) -> Dict[str, str]:
    """What a failure's text says: the counters made, and why it failed."""
    placeholders = {"helpers": _named(helpers), **more}
    if err is not None:
        placeholders["error"] = str(err)
    return placeholders


async def async_apply_energy_setup(
    hass: HomeAssistant, entry: Any, gap_ids: Iterable[str] | None,
) -> Dict[str, Any]:
    """Add the named gaps to Home Assistant's Energy settings.

    The gaps are worked out again now; an id that is not open any more is
    refused. The stored settings and the new entries are checked with Home
    Assistant's rules before any counter is made. Then the counters are
    made (or found), and everything is written in one update. Nothing
    existing is changed.

    Returns what was written and what Home Assistant's own check says about
    those entries. A failure raises; when a counter was made before it, the
    error names that counter, and the counter stays."""
    wanted = list(dict.fromkeys(str(i) for i in gap_ids or []))
    if not wanted:
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="energy_setup_nothing_named")

    lock = hass.data.setdefault(_LOCK_KEY, asyncio.Lock())
    async with lock:
        manager = await _async_manager(hass)
        prefs, v2, stored = _view(manager.data)
        open_gaps = {g.id: g for g in compute_gaps(
            hass, prefs, collect_known(entry))}
        unknown = [i for i in wanted if i not in open_gaps]
        if unknown:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="energy_setup_not_open",
                translation_placeholders={"ids": ", ".join(unknown)})
        gaps = [open_gaps[i] for i in wanted]
        blocked = [g.id for g in gaps if g.status == NOT_POSSIBLE]
        if blocked:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="energy_setup_not_possible",
                translation_placeholders={"ids": ", ".join(blocked)})

        # Everything that needs no counter is checked before one is made.
        try:
            _schema_output({name: (stored or {}).get(name) or []
                            for name in _stored_lists(v2)}, v2)
        except Exception as err:  # noqa: BLE001 — Home Assistant's own no
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="energy_setup_settings_invalid",
                translation_placeholders={"error": str(err)}) from err
        pending = {(g.id, c.field): _PENDING.format(n=n)
                   for n, (g, c) in enumerate(
                       (g, c) for g in gaps for c in g.counters)}
        try:
            _to_store(*build_update(prefs, gaps, pending), stored, v2)
        except _Stale as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="energy_setup_changed",
                translation_placeholders=_said([])) from err
        except Exception as err:  # noqa: BLE001
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="energy_setup_write_failed",
                translation_placeholders=_said([], err)) from err

        helpers: List[Dict[str, Any]] = []
        made: Dict[Tuple[str, str], str] = {}
        for gap in gaps:
            for counter in gap.counters:
                try:
                    helper = await _async_counter(hass, counter)
                except Exception as err:  # noqa: BLE001
                    raise HomeAssistantError(
                        translation_domain=DOMAIN,
                        translation_key="energy_setup_counter_failed",
                        translation_placeholders=_said(
                            helpers, err, sensor=counter.sensor)) from err
                helpers.append({"gap": gap.id, **helper})
                if not helper["entity_id"]:
                    raise HomeAssistantError(
                        translation_domain=DOMAIN,
                        translation_key="energy_setup_counter_failed",
                        translation_placeholders=_said(
                            helpers, "the helper has no sensor yet",
                            sensor=counter.sensor))
                made[(gap.id, counter.field)] = helper["entity_id"]

        # From here to the update nothing waits: the settings read here are
        # the settings written to.
        try:
            prefs, v2, stored = _view(manager.data)
            update, where = build_update(prefs, gaps, made)
            update, stored_where = _to_store(update, where, stored, v2)
        except _Stale as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="energy_setup_changed",
                translation_placeholders=_said(helpers)) from err
        except Exception as err:  # noqa: BLE001 — Home Assistant said no
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="energy_setup_write_failed",
                translation_placeholders=_said(helpers, err)) from err
        try:
            await manager.async_update(update)  # type: ignore[arg-type]  # the same keys as Home Assistant's own preferences
        except Exception as err:  # noqa: BLE001
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="energy_setup_write_failed",
                translation_placeholders=_said(helpers, err)) from err

        data: Any
        # what was written, in the layout SEM reads on every version
        data = energy_layout.legacy_prefs(manager.data or {})
        result: Dict[str, Any] = {
            "applied": list(where),
            "helpers_created": [h for h in helpers if h["created"]],
            "helpers_reused": [h for h in helpers if not h["created"]],
            "written": {gid: dict((data.get(name) or [])[index])
                        for gid, (name, index) in where.items()},
            "validation": None,
            "validation_error": None,
        }
        try:
            from homeassistant.components.energy.validate import async_validate
            checked = await async_validate(hass)
            result["validation"] = {}
            for gid, (name, index) in stored_where.items():
                per_entry = getattr(checked, name, [])
                result["validation"][gid] = (
                    _plain(per_entry[index]) if index < len(per_entry) else [])
        except Exception as err:  # noqa: BLE001 — written; the check is extra
            result["validation"] = None
            result["validation_error"] = repr(err)
        return result


# ───────────────────────── the action ─────────────────────────

async def _async_require_admin(hass: HomeAssistant, call: Any) -> None:
    """The Energy settings are an admin's in Home Assistant: to read what
    SEM would add to them, and to add it."""
    user_id = getattr(getattr(call, "context", None), "user_id", None)
    if not user_id:
        return
    user = await hass.auth.async_get_user(user_id)
    if user is None or not user.is_admin:
        raise Unauthorized(context=call.context)


async def async_handle_energy_setup(hass: HomeAssistant, call: Any) -> Dict[str, Any]:
    """The ``energy_setup`` action: ``check`` lists, ``apply`` adds."""
    await _async_require_admin(hass, call)
    data = call.data or {}
    entries = hass.config_entries.async_entries(DOMAIN)
    if not entries:
        raise ServiceValidationError(
            translation_domain=DOMAIN, translation_key="set_option_no_entry")
    wanted = data.get("entry_id")
    entry: Any
    entry = entries[0]
    if wanted:
        entry = next((e for e in entries if e.entry_id == wanted), None)
        if entry is None:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="energy_setup_unknown_entry",
                translation_placeholders={"entry_id": str(wanted)})
    if data.get("action") == "apply":
        return await async_apply_energy_setup(hass, entry, data.get("gaps") or [])
    gaps = await async_energy_setup_gaps(hass, entry)
    return {"gaps": [gap.as_dict() for gap in gaps]}
