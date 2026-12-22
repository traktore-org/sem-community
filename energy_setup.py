"""(#1526) Add what SEM found to Home Assistant's Energy settings.

Home Assistant measures, SEM decides. SEM already finds the solar, grid and
battery sensors, its chargers and its loads. This module compares that with
Home Assistant's Energy settings and offers to add what is missing there.

Two doors:

* ``async_energy_setup_gaps`` lists what is missing. It writes nothing.
* ``async_apply_energy_setup`` adds the named items, after the user said yes.

Rules:

* Only add. An entry the user made is never changed or removed, and a field
  that holds a value is never written over.
* Never a second solar, grid or battery entry beside one that exists.
* A power sensor is written only where its direction is certain: solar, a
  device, or a grid read as an import and an export sensor. A sensor that
  reads both directions in one number is left out.
* A source with only a power sensor gets its kWh counter from Home
  Assistant's own Integral helper. A sensor that reads both directions
  cannot be counted that way and is reported as ``not_possible``.
"""
from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Optional, Tuple

from homeassistant.core import HomeAssistant, valid_entity_id
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import ServiceValidationError, Unauthorized
from homeassistant.helpers import entity_registry as er

from .consts.core import DOMAIN
from .coordinator.units import is_power_unit

_LOGGER = logging.getLogger(__name__)

READY = "ready"
NEEDS_COUNTER = "needs_counter"
NOT_POSSIBLE = "not_possible"

SOURCE_KINDS = ("solar", "grid", "battery")
FIELD_KINDS = ("battery_soc", "battery_capacity", "power_sensor")
DEVICE_KIND = "device"

_SOURCES = "energy_sources"
_DEVICES = "device_consumption"

_COUNTER_STATE_CLASSES = ("total", "total_increasing")
_COUNTER_UNITS = ("Wh", "kWh", "MWh")

#: Home Assistant's Integral helper, and the settings that make a kWh
#: counter from a watt sensor.
_HELPER_DOMAIN = "integration"
_HELPER_SETTINGS: Dict[str, Any] = {
    "method": "left",
    "round": 3,
    "unit_prefix": "k",
    "unit_time": "h",
    "max_sub_interval": {"hours": 0, "minutes": 1, "seconds": 0},
}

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
REASON_NEEDS_COUNTER = (
    "Home Assistant needs a kWh counter. SEM only knows the power sensor "
    "{sensor}, so a counter is made from it.")
REASON_NOT_POSSIBLE = (
    "{sensor} reads both directions in one number. Home Assistant needs one "
    "kWh counter for each direction.")
REASON_BATTERY_SOC = "The battery in Home Assistant has no charge level sensor."
REASON_BATTERY_CAPACITY = "The battery in Home Assistant has no size."
REASON_POWER_SENSOR = "This entry in Home Assistant has no power sensor."
REASON_DEVICE = "{name} is not in Home Assistant's device list."

_LOCK_KEY = f"{DOMAIN}_energy_setup_lock"


@dataclass(frozen=True)
class Counter:
    """A kWh counter to make: the field it fills and the sensor it counts."""

    field: str
    sensor: str
    name: str


@dataclass(frozen=True)
class Gap:
    """One thing SEM knows that the Energy settings do not hold."""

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

    def as_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "kind": self.kind,
            "status": self.status,
            "reason": self.reason,
            "writes": dict(self.writes),
            "needs_counter": [
                {"field": c.field, "sensor": c.sensor, "name": c.name}
                for c in self.counters],
            "target": dict(self.target) if self.target else None,
            "sensor": self.sensor,
        }


class _Stale(Exception):
    """The Energy settings changed between the check and the write."""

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


def _helper_counter(hass: HomeAssistant, sensor: str) -> Optional[str]:
    """The kWh counter an Integral helper already makes from ``sensor``."""
    registry = er.async_get(hass)
    for helper in hass.config_entries.async_entries(_HELPER_DOMAIN):
        if (helper.options or {}).get("source") != sensor:
            continue
        for ent in er.async_entries_for_config_entry(registry, helper.entry_id):
            if ent.domain == "sensor" and _is_counter(hass, ent.entity_id):
                return ent.entity_id
    return None


# ───────────────────────── what SEM knows ─────────────────────────

@dataclass(frozen=True)
class _Battery:
    power: Optional[str] = None
    charge: Optional[str] = None
    discharge: Optional[str] = None
    soc: Optional[str] = None
    capacity: Optional[float] = None
    #: from the entry's own settings (one for the home), not one battery's
    whole_home: bool = False


@dataclass(frozen=True)
class _Device:
    name: str
    power: Optional[str] = None
    energy: Optional[str] = None


@dataclass
class Known:
    """What SEM reads, by kind. Entity ids only; nothing checked yet."""

    solar_power: Optional[str] = None
    solar_energy: Optional[str] = None
    #: power sensor → the counter of the solar source SEM found it for
    solar_found: Dict[str, str] = field(default_factory=dict)
    grid_power: Optional[str] = None            # both directions in one
    grid_import_power: Optional[str] = None     # the two-sensor pair
    grid_export_power: Optional[str] = None
    grid_import_energy: Optional[str] = None
    grid_export_energy: Optional[str] = None
    batteries: List[_Battery] = field(default_factory=list)
    devices: List[_Device] = field(default_factory=list)


def _positive(value: Any) -> Optional[float]:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if value > 0 else None


def collect_known(entry: Any) -> Known:
    """Read SEM's picks from its config entry and its running coordinator."""
    cfg: Dict[str, Any] = {**(getattr(entry, "data", None) or {}),
                           **(getattr(entry, "options", None) or {})}
    coordinator = getattr(entry, "runtime_data", None)
    live = getattr(coordinator, "config", None)
    live = live if isinstance(live, dict) else {}
    ed = getattr(coordinator, "_energy_dashboard_config", None)
    reader = getattr(coordinator, "_sensor_reader", None)

    known = Known(
        solar_power=_entity(cfg.get("solar_production_sensor"))
        or _entity(cfg.get("solar_power_sensor")),
        solar_energy=_entity(cfg.get("solar_energy_sensor")),
        grid_power=_entity(cfg.get("grid_power_sensor")),
        grid_import_power=_entity(cfg.get("grid_import_power_entity")),
        grid_export_power=_entity(cfg.get("grid_export_power_entity")),
        grid_import_energy=_entity(cfg.get("grid_import_energy_sensor")),
        grid_export_energy=_entity(cfg.get("grid_export_energy_sensor")),
    )

    # Power sensors SEM found for a solar source that had only a counter.
    found = getattr(ed, "derived_units", None)
    solar_counters = getattr(ed, "solar_energy_list", None)
    if isinstance(found, dict) and isinstance(solar_counters, (list, tuple)):
        for power, counter in found.items():
            if _entity(power) and counter in solar_counters:
                known.solar_found[power] = counter

    home = _Battery(
        power=_entity(cfg.get("battery_power_sensor")),
        charge=_entity(cfg.get("battery_charge_energy_sensor")),
        discharge=_entity(cfg.get("battery_discharge_energy_sensor")),
        soc=_entity(cfg.get("battery_soc_sensor")),
        capacity=_positive(cfg.get("battery_capacity_kwh")),
        whole_home=True,
    )
    if home.power or home.charge or home.discharge:
        known.batteries.append(home)
    # Each battery's charge level sensor as the reader found it.
    by_power = getattr(reader, "_soc_entity_by_power", None)
    unit_counters = getattr(ed, "battery_unit_counters", None)
    unit_counters = unit_counters if isinstance(unit_counters, dict) else {}
    if isinstance(by_power, dict):
        for power, soc in by_power.items():
            if not (_entity(power) and _entity(soc)):
                continue
            pair = unit_counters.get(power)
            charge, discharge = (pair if isinstance(pair, (list, tuple))
                                 and len(pair) == 2 else (None, None))
            known.batteries.append(_Battery(
                power=power, charge=_entity(charge),
                discharge=_entity(discharge), soc=soc))

    chargers = live.get("ev_chargers")
    if not isinstance(chargers, list):
        chargers = cfg.get("ev_chargers")
    chargers = [c for c in chargers if isinstance(c, dict)] \
        if isinstance(chargers, list) else []
    for charger in chargers:
        name = charger.get("name") or charger.get("id") or "Charger"
        power = _entity(charger.get("ev_charging_power_sensor"))
        energy = _entity(charger.get("ev_total_energy_sensor"))
        if len(chargers) == 1:
            # an older entry holds its one charger's sensors at the top
            power = power or _entity(cfg.get("ev_charging_power_sensor"))
            energy = energy or _entity(cfg.get("ev_total_energy_sensor"))
        known.devices.append(_Device(name=str(name), power=power, energy=energy))

    rows: Any = None
    registry = getattr(coordinator, "_device_registry", None)
    try:
        if registry is not None:
            rows = registry.get_devices_for_sensor()
    except Exception as err:  # noqa: BLE001 — a check never breaks on a load
        _LOGGER.debug("energy setup: the load list could not be read: %s", err)
    for did, row in rows.items() if isinstance(rows, dict) else []:
        if not isinstance(row, dict):
            continue
        if row.get("is_ev") or row.get("device_type") in ("ev_charger", "battery"):
            continue
        # only a load SEM drives
        if row.get("has_control_handle") is not True or row.get("user_hands_off"):
            continue
        name = row.get("name")
        known.devices.append(_Device(
            name=str(name) if isinstance(name, str) and name else str(did),
            power=_entity(row.get("power_entity")),
            energy=_entity(row.get("energy_sensor"))))
    return known


# ───────────────────────── the gaps ─────────────────────────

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


def _solar_gap(hass: HomeAssistant, known: Known) -> Optional[Gap]:
    power = known.solar_power if _is_power(hass, known.solar_power) else None
    counter = (known.solar_energy if _is_counter(hass, known.solar_energy)
               else power and _helper_counter(hass, power))
    writes: Dict[str, Any] = {"type": "solar"}
    if counter:
        writes["stat_energy_from"] = counter
    if power:
        writes["stat_rate"] = power
    writes["config_entry_solar_forecast"] = None
    if counter:
        return Gap(id=f"solar:{counter}", kind="solar", status=READY,
                   reason=REASON_NO_SOURCE["solar"], writes=writes)
    if power:
        return Gap(
            id=f"solar:{power}", kind="solar", status=NEEDS_COUNTER,
            reason=REASON_NEEDS_COUNTER.format(sensor=power), writes=writes,
            counters=(Counter("stat_energy_from", power, HELPER_NAMES["solar"]),))
    return None


def _grid_pair(hass: HomeAssistant, known: Known) -> Optional[Tuple[str, str]]:
    """The import and export power sensors, when SEM reads the grid as two."""
    if (_is_power(hass, known.grid_import_power)
            and _is_power(hass, known.grid_export_power)
            and known.grid_import_power != known.grid_export_power):
        return known.grid_import_power, known.grid_export_power  # type: ignore[return-value]
    return None


def _grid_gap(hass: HomeAssistant, known: Known) -> Optional[Gap]:
    pair = _grid_pair(hass, known)
    writes = _empty_grid()
    if pair:
        writes["power_config"] = {"stat_rate_from": pair[0], "stat_rate_to": pair[1]}
    counters: List[Counter] = []
    imp = known.grid_import_energy if _is_counter(hass, known.grid_import_energy) else None
    exp = known.grid_export_energy if _is_counter(hass, known.grid_export_energy) else None
    if imp is None and pair:
        imp = _helper_counter(hass, pair[0])
        if imp is None:
            counters.append(Counter("stat_energy_from", pair[0],
                                    HELPER_NAMES["grid_import"]))
    if exp is None and pair:
        exp = _helper_counter(hass, pair[1])
        if exp is None:
            counters.append(Counter("stat_energy_to", pair[1],
                                    HELPER_NAMES["grid_export"]))
    if imp:
        writes["stat_energy_from"] = imp
    if exp and exp != imp:
        writes["stat_energy_to"] = exp
    if imp or any(c.field == "stat_energy_from" for c in counters):
        anchor = imp or pair[0]  # type: ignore[index]
        if counters:
            return Gap(
                id=f"grid:{anchor}", kind="grid", status=NEEDS_COUNTER,
                reason=REASON_NEEDS_COUNTER.format(
                    sensor=" and ".join(c.sensor for c in counters)),
                writes=writes, counters=tuple(counters))
        return Gap(id=f"grid:{anchor}", kind="grid", status=READY,
                   reason=REASON_NO_SOURCE["grid"], writes=writes)
    if _is_power(hass, known.grid_power):
        return Gap(
            id=f"grid:{known.grid_power}", kind="grid", status=NOT_POSSIBLE,
            reason=REASON_NOT_POSSIBLE.format(sensor=known.grid_power),
            sensor=known.grid_power)
    return None


def _battery_gap(hass: HomeAssistant, known: Known) -> Optional[Gap]:
    home = next((b for b in known.batteries if b.whole_home), None)
    if home is None:
        return None
    if (_is_counter(hass, home.charge) and _is_counter(hass, home.discharge)
            and home.charge != home.discharge):
        writes: Dict[str, Any] = {
            "type": "battery",
            "stat_energy_from": home.discharge,
            "stat_energy_to": home.charge,
        }
        if _exists(hass, home.soc):
            writes["stat_soc"] = home.soc
        if home.capacity:
            writes["capacity"] = home.capacity
        return Gap(id=f"battery:{home.discharge}", kind="battery", status=READY,
                   reason=REASON_NO_SOURCE["battery"], writes=writes)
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


def _battery_field_gaps(hass: HomeAssistant, known: Known,
                        batteries: List[Dict[str, Any]]) -> List[Gap]:
    gaps: List[Gap] = []
    for source in batteries:
        anchor = _source_anchor(source)
        if anchor is None:
            continue
        mine = [b for b in known.batteries
                if _battery_entry_matches(source, b)
                # one of SEM's batteries must be one entry here, not two
                and sum(_battery_entry_matches(s, b) for s in batteries) == 1]
        if source.get("stat_soc") is None:
            socs = {b.soc for b in mine if _exists(hass, b.soc)}
            if len(socs) == 1:
                soc = socs.pop()
                gaps.append(Gap(
                    id=f"battery_soc:{anchor[1]}={soc}", kind="battery_soc",
                    status=READY, reason=REASON_BATTERY_SOC,
                    writes={"stat_soc": soc}, target=_target("battery", anchor)))
        if (len(batteries) == 1 and source.get("capacity") is None
                and source.get("entity_capacity") is None):
            sizes = {b.capacity for b in mine if b.whole_home and b.capacity}
            if len(sizes) == 1:
                size = sizes.pop()
                gaps.append(Gap(
                    id=f"battery_capacity:{anchor[1]}={size}",
                    kind="battery_capacity", status=READY,
                    reason=REASON_BATTERY_CAPACITY,
                    writes={"capacity": size}, target=_target("battery", anchor)))
    return gaps


def _solar_power_gaps(hass: HomeAssistant, known: Known,
                      solars: List[Dict[str, Any]]) -> List[Gap]:
    by_counter: Dict[str, set] = {}
    for power, counter in known.solar_found.items():
        by_counter.setdefault(counter, set()).add(power)
    # SEM's own pair is one for the home: it names an entry only when
    # there is one.
    if len(solars) == 1 and known.solar_power and known.solar_energy:
        by_counter.setdefault(known.solar_energy, set()).add(known.solar_power)
    gaps: List[Gap] = []
    for source in solars:
        counter = source.get("stat_energy_from")
        if source.get("stat_rate") is not None or not isinstance(counter, str):
            continue
        powers = {p for p in by_counter.get(counter, ()) if _is_power(hass, p)}
        if len(powers) != 1:
            continue
        power = powers.pop()
        gaps.append(Gap(
            id=f"power_sensor:{counter}={power}", kind="power_sensor",
            status=READY, reason=REASON_POWER_SENSOR,
            writes={"stat_rate": power},
            target=_target("solar", ("stat_energy_from", counter))))
    return gaps


def _grid_power_gaps(hass: HomeAssistant, known: Known,
                     grids: List[Dict[str, Any]]) -> List[Gap]:
    pair = _grid_pair(hass, known)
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
        status=READY, reason=REASON_POWER_SENSOR,
        writes={"power_config": {"stat_rate_from": pair[0],
                                 "stat_rate_to": pair[1]}},
        target=_target("grid", anchor))]


def _device_gaps(hass: HomeAssistant, known: Known,
                 listed: List[Any]) -> List[Gap]:
    listed = [d for d in listed if isinstance(d, dict)]
    counters = {d.get("stat_consumption") for d in listed}
    rates = {d.get("stat_rate") for d in listed} - {None}
    gaps: List[Gap] = []
    seen: set = set()
    for device in known.devices:
        power = device.power if _is_power(hass, device.power) else None
        counter = (device.energy if _is_counter(hass, device.energy)
                   else power and _helper_counter(hass, power))
        key = counter or power
        if key is None or key in seen:
            continue
        seen.add(key)
        if counter and counter in counters:
            # listed: only its power sensor may be missing
            entry = next(d for d in listed if d.get("stat_consumption") == counter)
            if power and entry.get("stat_rate") is None and power not in rates:
                gaps.append(Gap(
                    id=f"power_sensor:{counter}={power}", kind="power_sensor",
                    status=READY, reason=REASON_POWER_SENSOR,
                    writes={"stat_rate": power},
                    target={"list": _DEVICES, "type": None,
                            "field": "stat_consumption", "value": counter}))
            continue
        if power in rates:
            continue          # listed under another counter
        writes: Dict[str, Any] = {}
        if counter:
            writes["stat_consumption"] = counter
        if power:
            writes["stat_rate"] = power
        writes["name"] = device.name
        reason = REASON_DEVICE.format(name=device.name)
        if counter:
            gaps.append(Gap(id=f"device:{counter}", kind=DEVICE_KIND,
                            status=READY, reason=reason, writes=writes))
        else:
            gaps.append(Gap(
                id=f"device:{power}", kind=DEVICE_KIND, status=NEEDS_COUNTER,
                reason=REASON_NEEDS_COUNTER.format(sensor=power), writes=writes,
                counters=(Counter("stat_consumption", power,  # type: ignore[arg-type]
                                  HELPER_NAME_DEVICE.format(name=device.name)),)))
    return gaps


def compute_gaps(hass: HomeAssistant, prefs: Optional[Dict[str, Any]],
                 known: Known) -> List[Gap]:
    """What ``known`` holds that ``prefs`` (the Energy settings) do not."""
    prefs = prefs if isinstance(prefs, dict) else {}
    sources = [s for s in prefs.get(_SOURCES) or [] if isinstance(s, dict)]
    gaps: List[Gap] = []

    solars = _of_type(sources, "solar")
    grids = _of_type(sources, "grid")
    batteries = _of_type(sources, "battery")
    for existing, find, more in (
        (solars, _solar_gap, _solar_power_gaps),
        (grids, _grid_gap, _grid_power_gaps),
        (batteries, _battery_gap, _battery_field_gaps),
    ):
        if existing:
            gaps.extend(more(hass, known, existing))
            continue
        gap = find(hass, known)
        if gap is not None:
            gaps.append(gap)
    gaps.extend(_device_gaps(hass, known, list(prefs.get(_DEVICES) or [])))

    unique: Dict[str, Gap] = {}
    for gap in gaps:
        unique.setdefault(gap.id, gap)
    return list(unique.values())


async def _async_manager(hass: HomeAssistant):
    from homeassistant.components.energy.data import async_get_manager
    return await async_get_manager(hass)


async def async_energy_setup_gaps(hass: HomeAssistant, entry: Any) -> List[Gap]:
    """What SEM knows that Home Assistant's Energy settings do not hold.

    Reads only. Each gap says what would be written and whether it is
    ``ready``, ``needs_counter`` (a kWh counter is made first) or
    ``not_possible``."""
    manager = await _async_manager(hass)
    return compute_gaps(hass, manager.data, collect_known(entry))


# ───────────────────────── the write ─────────────────────────

def _find(entries: List[Dict[str, Any]], target: Dict[str, Any]) -> List[int]:
    return [
        i for i, e in enumerate(entries)
        if isinstance(e, dict)
        and (target.get("type") is None or e.get("type") == target["type"])
        and e.get(target["field"]) == target["value"]
    ]


def build_update(
    prefs: Optional[Dict[str, Any]], gaps: Iterable[Gap],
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
    changed: set = set()
    where: Dict[str, Tuple[str, int]] = {}
    for gap in gaps:
        if gap.kind in FIELD_KINDS:
            target = gap.target or {}
            entries = lists[target["list"]]
            hits = _find(entries, target)
            if len(hits) != 1:
                raise _Stale(gap.id)
            old = entries[hits[0]]
            guard = set(gap.writes)
            if "capacity" in guard:
                guard.add("entity_capacity")
            if "power_config" in guard:
                guard.add("stat_rate")
            if any(old.get(key) is not None for key in guard):
                raise _Stale(gap.id)        # a set value is never written over
            entries[hits[0]] = {**old, **gap.writes}
            changed.add(target["list"])
            where[gap.id] = (target["list"], hits[0])
            continue
        new = dict(gap.writes)
        for counter in gap.counters:
            new[counter.field] = made[(gap.id, counter.field)]
        if gap.kind == DEVICE_KIND:
            entries = lists[_DEVICES]
            if any(isinstance(e, dict)
                   and (e.get("stat_consumption") == new.get("stat_consumption")
                        or (new.get("stat_rate") is not None
                            and e.get("stat_rate") == new.get("stat_rate")))
                   for e in entries):
                raise _Stale(gap.id)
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


def _check_shape(update: Dict[str, List[Dict[str, Any]]]) -> None:
    """Home Assistant's own rules for the Energy settings. Its manager does
    not check what it is given; the websocket command does, with these."""
    from homeassistant.components.energy.data import (
        DEVICE_CONSUMPTION_SCHEMA,
        ENERGY_SOURCE_SCHEMA,
    )
    if _SOURCES in update:
        ENERGY_SOURCE_SCHEMA(update[_SOURCES])
    for device in update.get(_DEVICES, []):
        DEVICE_CONSUMPTION_SCHEMA(device)


async def _async_make_counter(hass: HomeAssistant, counter: Counter) -> Dict[str, Any]:
    """Make a kWh counter with Home Assistant's Integral helper. Returns
    the helper's entry id and its sensor, found by that entry id."""
    flow = hass.config_entries.flow
    result = await flow.async_init(_HELPER_DOMAIN, context={"source": "user"})
    result = await flow.async_configure(result["flow_id"], {
        "name": counter.name, "source": counter.sensor, **_HELPER_SETTINGS})
    made = result.get("result")
    if result.get("type") != FlowResultType.CREATE_ENTRY or made is None:
        flow_id = result.get("flow_id")
        if flow_id:
            try:
                flow.async_abort(flow_id)
            except Exception:  # noqa: BLE001 — the flow is gone already
                pass
        raise RuntimeError(
            f"The Integral helper for {counter.sensor} was not created "
            f"({result.get('errors') or result.get('reason') or result.get('type')}).")
    registry = er.async_get(hass)
    for _ in range(20):
        for ent in er.async_entries_for_config_entry(registry, made.entry_id):
            if ent.domain == "sensor":
                return {"entry_id": made.entry_id, "entity_id": ent.entity_id,
                        "sensor": counter.sensor, "name": counter.name}
        await asyncio.sleep(0.1)
    return {"entry_id": made.entry_id, "entity_id": None,
            "sensor": counter.sensor, "name": counter.name}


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


def _result(**changes: Any) -> Dict[str, Any]:
    return {"ok": False, "applied": [], "helpers_created": [], "written": {},
            "validation": {}, "validation_error": None, "error": None,
            **changes}


async def async_apply_energy_setup(
    hass: HomeAssistant, entry: Any, gap_ids: Iterable[str],
) -> Dict[str, Any]:
    """Add the named gaps to Home Assistant's Energy settings.

    The gaps are worked out again now; an id that is not open any more is
    refused. Everything is built first, then written in one update. Nothing
    existing is changed. Returns what was written and what Home Assistant's
    own check says about those entries. A failure after a counter was made
    names that counter; it is not removed."""
    wanted = list(dict.fromkeys(str(i) for i in gap_ids or []))
    if not wanted:
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="energy_setup_nothing_named")

    lock = hass.data.setdefault(_LOCK_KEY, asyncio.Lock())
    async with lock:
        manager = await _async_manager(hass)
        open_gaps = {g.id: g for g in compute_gaps(
            hass, manager.data, collect_known(entry))}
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

        helpers: List[Dict[str, Any]] = []
        made: Dict[Tuple[str, str], str] = {}
        for gap in gaps:
            for counter in gap.counters:
                try:
                    helper = await _async_make_counter(hass, counter)
                except Exception as err:  # noqa: BLE001 — reported, not raised
                    return _result(helpers_created=helpers, error=str(err))
                helpers.append({"gap": gap.id, **helper})
                if not helper["entity_id"]:
                    return _result(
                        helpers_created=helpers,
                        error=f"The counter made from {counter.sensor} has "
                              "no sensor yet.")
                made[(gap.id, counter.field)] = helper["entity_id"]

        # From here to the update nothing waits: the settings read here are
        # the settings written to.
        try:
            update, where = build_update(manager.data, gaps, made)
            _check_shape(update)
        except _Stale as err:
            return _result(
                helpers_created=helpers,
                error=f"The Energy settings changed since the check "
                      f"({err.gap_id}). Nothing was written. Check again.")
        except Exception as err:  # noqa: BLE001 — Home Assistant said no
            return _result(
                helpers_created=helpers,
                error=f"Home Assistant does not accept these settings: "
                      f"{err}. Nothing was written.")
        try:
            await manager.async_update(update)  # type: ignore[arg-type]
        except Exception as err:  # noqa: BLE001
            return _result(
                helpers_created=helpers,
                error=f"Home Assistant could not save the Energy settings: {err}")

        data = manager.data or {}
        written = {gid: dict((data.get(name) or [])[index])
                   for gid, (name, index) in where.items()}
        result = _result(ok=True, applied=list(where), helpers_created=helpers,
                         written=written)
        try:
            from homeassistant.components.energy.validate import async_validate
            checked = await async_validate(hass)
            for gid, (name, index) in where.items():
                per_entry = getattr(checked, name, [])
                result["validation"][gid] = (
                    _plain(per_entry[index]) if index < len(per_entry) else [])
        except Exception as err:  # noqa: BLE001 — written; the check is extra
            result["validation_error"] = (
                f"Home Assistant's check could not run: {err!r}")
        return result


# ───────────────────────── the action ─────────────────────────

async def _async_require_admin(hass: HomeAssistant, call: Any) -> None:
    """Changing the Energy settings is an admin's job in Home Assistant."""
    user_id = getattr(getattr(call, "context", None), "user_id", None)
    if not user_id:
        return
    user = await hass.auth.async_get_user(user_id)
    if user is None or not user.is_admin:
        raise Unauthorized(context=call.context)


async def async_handle_energy_setup(hass: HomeAssistant, call: Any) -> Dict[str, Any]:
    """The ``energy_setup`` action: ``check`` lists, ``apply`` adds."""
    data = call.data or {}
    entries = hass.config_entries.async_entries(DOMAIN)
    wanted = data.get("entry_id")
    entry = next((e for e in entries if e.entry_id == wanted),
                 entries[0] if entries else None)
    if entry is None:
        raise ServiceValidationError(
            translation_domain=DOMAIN, translation_key="set_option_no_entry")
    if data.get("action") == "apply":
        await _async_require_admin(hass, call)
        return await async_apply_energy_setup(hass, entry, data.get("gaps") or [])
    gaps = await async_energy_setup_gaps(hass, entry)
    return {"gaps": [gap.as_dict() for gap in gaps]}
