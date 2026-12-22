"""(#1535) What an AI assistant needs to walk a user through SEM's setup.

Home Assistant measures, SEM decides. Three things, all small and plain:

* ``build_readings``: what SEM reads right now, in watts and in words, with
  the sensor each number comes from, so a wrong direction shows.
* ``sensor_candidates``: the sensors SEM's own detection proposes for a part.
  It proposes; it sets nothing.
* ``async_set_sensor``: sets one of SEM's own sensor picks, after the same
  checks the setup form's pickers make, through the dashboard's own write
  (the ``set_option`` action). SEM reloads after it.

Nothing here moves a device, flips a sign or changes a mode.
"""
from __future__ import annotations

import logging
import math
from dataclasses import dataclass
from typing import Any, Dict, List, Optional

from homeassistant.core import HomeAssistant, valid_entity_id
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.util import dt as dt_util

from .const import BATTERY_FLIP_SENSORS_KEY, DOMAIN
from .coordinator.units import is_power_unit, power_state_to_watts
from .ha_energy_reader import battery_units, one_battery_soc
from .setup_check import QUIET_W, build_setup_check
from .utils.own_entity import is_sem_entity

_LOGGER = logging.getLogger(__name__)

_READS = "System › What SEM reads"
#: where a person turns a direction around (the tools never do)
GRID_SIGN_PLACE = f"{_READS} › Grid sign"
BATTERY_SIGN_PLACE = f"{_READS} › Battery sign"
_MAX_LISTED = 8
_MAX_SENSORS = 4

_FITS = {
    "power": "A sensor of the device itself that reads power in W or kW.",
    "soc": "A sensor of the battery itself with device class battery and unit %.",
    "energy": "A kWh counter of the device itself.",
}


@dataclass(frozen=True)
class Part:
    """One thing SEM reads that its own setup can look for."""

    label: str                       # the row's name on the System screen
    kind: str                        # power | soc | energy
    where: str                       # where a person sets it
    proposal: Optional[str] = None   # key in propose_energy_sources' answer
    option: Optional[str] = None     # SEM's option for the pick; None: no tool sets it
    role: Optional[str] = None       # a charger's role in the detection report
    why_not: str = ""                # why no tool sets it


_PAIR_WHY = ("The grid import and export sensors are saved together: one "
             "alone reads the other direction as 0 W.")
_CHARGER_WHY = "A charger's sensors are saved with its control, on its own page."

PARTS: Dict[str, Part] = {
    "solar_power": Part("Solar power sensor", "power", f"{_READS} › Solar power sensor",
                        proposal="solar_power_sensor", option="solar_production_sensor"),
    "grid_power": Part("Grid power", "power", f"{_READS} › Grid power",
                       proposal="grid_import_power_sensor", option="grid_power_sensor"),
    "battery_power": Part("Battery power sensor", "power", f"{_READS} › Battery power sensor",
                          proposal="battery_power_sensor", option="battery_power_sensor"),
    "battery_soc": Part("Battery charge level sensor", "soc",
                        "System › Battery rules › Battery charge level sensor",
                        proposal="battery_soc_sensor", option="battery_soc_sensor"),
    "grid_import_power": Part("Grid import sensor", "power", f"{_READS} › Grid import sensor",
                              proposal="grid_import_power_entity", why_not=_PAIR_WHY),
    "grid_export_power": Part("Grid export sensor", "power", f"{_READS} › Grid export sensor",
                              proposal="grid_export_power_entity", why_not=_PAIR_WHY),
    "charger_power": Part("Charger power sensor", "power", "System › Chargers",
                          role="ev_charging_power_sensor", why_not=_CHARGER_WHY),
    "charger_energy": Part("Charger total energy sensor", "energy", "System › Chargers",
                           role="ev_total_energy_sensor", why_not=_CHARGER_WHY),
}
SETTABLE_PARTS = tuple(name for name, part in PARTS.items() if part.option)


# ───────────────────────── small readers ─────────────────────────

def _num(value: Any) -> Optional[float]:
    """A finite number, or None."""
    if isinstance(value, bool) or value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _power_words(watts: float) -> str:
    size = abs(watts)
    return f"{size / 1000:.1f} kW" if size >= 1000 else f"{round(size)} W"


def _ids(*values: Any) -> List[str]:
    """Entity ids out of strings, lists and pairs; each one once."""
    out: List[str] = []
    for value in values:
        if isinstance(value, str):
            value = [value]
        for item in value if isinstance(value, (list, tuple)) else []:
            if isinstance(item, (list, tuple)):
                out.extend(i for i in item if isinstance(i, str) and "." in i)
            elif isinstance(item, str) and "." in item:
                out.append(item)
    return list(dict.fromkeys(out))


def _age_s(hass: HomeAssistant, sensors: List[str]) -> Optional[int]:
    """Seconds since the oldest of ``sensors`` last reported; None unread."""
    ages = []
    for entity_id in sensors:
        state = hass.states.get(entity_id)
        stamp = getattr(state, "last_reported", None) or getattr(state, "last_updated", None)
        if stamp is not None:
            ages.append((dt_util.utcnow() - stamp).total_seconds())
    return max(0, round(max(ages))) if ages else None


def _reading(hass: HomeAssistant, watts: Any, sensors: List[str], says) -> Dict[str, Any]:
    number = _num(watts)
    out: Dict[str, Any] = {
        "watts": None if number is None else round(number),
        "says": "not read yet" if number is None else says(number),
    }
    if len(sensors) == 1:
        out["sensor"] = sensors[0]
    elif sensors:
        out["sensors"] = sensors[:_MAX_SENSORS]
    if sensors:
        out["age_s"] = _age_s(hass, sensors)
    return out


def _solar_says(watts: float) -> str:
    return f"producing {_power_words(watts)}" if watts > QUIET_W else "no solar power right now"


def _grid_says(watts: float) -> str:
    # SEM's sign: − is import, + is export
    if watts < -QUIET_W:
        return f"importing {_power_words(watts)}"
    return f"exporting {_power_words(watts)}" if watts > QUIET_W else "near zero"


def _battery_says(watts: float) -> str:
    # SEM's sign: + is charge, − is discharge
    if watts > QUIET_W:
        return f"charging {_power_words(watts)}"
    return f"discharging {_power_words(watts)}" if watts < -QUIET_W else "idle"


def _house_says(watts: float) -> str:
    return f"using {_power_words(watts)}"


def _charger_says(watts: float) -> str:
    return f"charging {_power_words(watts)}" if watts > QUIET_W else "not charging"


_SIGN_WORDS = {
    "told": "The user set the direction.",
    "learned": "SEM learned the direction from the kWh counters.",
    "known": "The direction is fixed by the meter: no learning needed.",
    "not_learned_yet": "SEM has not learned the direction yet. Ask the user if it is right.",
    "unknown": "SEM cannot say how it knows the direction.",
}


def _grid_sign(reader: Any) -> str:
    try:
        decision = reader.grid_sign_decision()
    except Exception:  # noqa: BLE001 — a half-started reader has no answer
        return "unknown"
    if decision.source == "option" or decision.flip:
        return "told"
    return {"pair": "known", "model": "known", "lock": "learned"}.get(
        decision.source, "not_learned_yet")


def _battery_sign(config: Dict[str, Any], reader: Any) -> str:
    if reader is None:
        return "unknown"
    if config.get("battery_sign_user_flip") or config.get(BATTERY_FLIP_SENSORS_KEY):
        return "told"
    if getattr(reader, "_battery_read_is_pair", False) is True:
        return "known"
    detected = getattr(reader, "_battery_sign_detected", None)
    if isinstance(detected, dict) and detected and all(detected.values()):
        return "learned"
    return "not_learned_yet"


def _energy_config(coordinator: Any) -> Any:
    """The Energy settings as SEM read them, or None."""
    reader = getattr(coordinator, "_sensor_reader", None)
    return (getattr(reader, "_energy_dashboard_config", None)
            or getattr(coordinator, "_energy_dashboard_config", None))


def _grid_sensors(reader: Any, config: Dict[str, Any], check: Any) -> List[str]:
    """The sensor(s) this cycle's grid number came from."""
    _kind, _, ids = str(getattr(reader, "_grid_source_key", None) or "").partition(":")
    found = _ids([i for i in ids.split("|") if "." in i])
    if found:
        return found
    return _ids(config.get("grid_power_sensor"),
                getattr(check, "grid_entity", None),
                list(getattr(check, "grid_pair", None) or ()))


# ───────────────────────── what SEM reads now ─────────────────────────

def build_readings(hass: HomeAssistant, coordinator: Any) -> Dict[str, Any]:
    """Solar, grid, battery, house and each charger as SEM reads them now.

    The watts carry SEM's own signs (grid − import, battery − discharge);
    ``says`` puts the direction in words, so the user can say whether it is
    right. Reads only."""
    config = getattr(coordinator, "config", None) or {}
    data = getattr(coordinator, "data", None)
    data = data if isinstance(data, dict) else {}
    reader = getattr(coordinator, "_sensor_reader", None)
    ed = _energy_config(coordinator)
    try:
        check = build_setup_check(hass, ed) if ed is not None else None
    except Exception:  # noqa: BLE001 — the raw read is extra
        check = None

    solar = _reading(
        hass, data.get("solar_power"),
        _ids(config.get("solar_production_sensor"))
        or _ids(getattr(ed, "solar_power_list", None))
        or _ids(getattr(ed, "solar_power", None)), _solar_says)

    grid = _reading(hass, data.get("grid_power"),
                    _grid_sensors(reader, config, check), _grid_says)
    grid["sign_from"] = _grid_sign(reader)
    grid["sign_note"] = _SIGN_WORDS[grid["sign_from"]]
    grid["wrong_direction"] = f"The user turns it around in {GRID_SIGN_PLACE}."

    try:
        from .coordinator.coordinator import battery_unseen
        no_battery = bool(battery_unseen(coordinator))
    except Exception:  # noqa: BLE001 — not known is not "none"
        no_battery = False
    if no_battery and data:
        battery: Dict[str, Any] = {"watts": None, "says": "SEM sees no battery."}
    else:
        battery = _reading(
            hass, data.get("battery_power"),
            _ids(config.get("battery_power_sensor"))
            # one sensor for each battery, combined ones and pairs alike
            or _ids(battery_units(ed))
            or _ids(getattr(ed, "battery_power", None)),
            _battery_says)
        level = _num(data.get("battery_soc"))
        battery["level_percent"] = None if level is None else round(level)
        battery["sign_from"] = _battery_sign(config, reader)
        battery["sign_note"] = _SIGN_WORDS[battery["sign_from"]]
        battery["wrong_direction"] = f"The user turns it around in {BATTERY_SIGN_PLACE}."

    house = _reading(hass, data.get("home_consumption_power"),
                     _ids(config.get("house_power_sensor")), _house_says)
    if "sensor" not in house:
        house["note"] = "Worked out by SEM from the other readings."

    chargers = []
    for charger in config.get("ev_chargers") or []:
        if not isinstance(charger, dict):
            continue
        sensors = _ids(charger.get("ev_charging_power_sensor"))
        watts = power_state_to_watts(hass.states.get(sensors[0])) if sensors else None
        row = _reading(hass, watts, sensors, _charger_says)
        if not sensors:
            row["says"] = "no power sensor set"
        chargers.append({"name": str(charger.get("name") or charger.get("id") or "Charger"),
                         **row})

    return {
        "ready": bool(data),
        "solar": solar, "grid": grid, "battery": battery, "house": house,
        "chargers": chargers[:_MAX_LISTED],
        "check": ("Ask the user what the home does right now, and compare. "
                  "A wrong direction is the user's to turn around; no tool does it."),
    }


# ───────────────────────── what an entity is ─────────────────────────

def _entry(hass: HomeAssistant, entity_id: str) -> Any:
    try:
        return er.async_get(hass).async_get(entity_id)
    except Exception:  # noqa: BLE001 — no registry is "not known there"
        return None


def _unit_and_class(hass: HomeAssistant, entity_id: str) -> tuple:
    """Unit and device class: from the state, else from the registry."""
    state = hass.states.get(entity_id)
    attrs = getattr(state, "attributes", None) or {}
    entry = _entry(hass, entity_id)
    unit = attrs.get("unit_of_measurement") or getattr(entry, "unit_of_measurement", None)
    device_class = (attrs.get("device_class") or getattr(entry, "device_class", None)
                    or getattr(entry, "original_device_class", None))
    return (str(unit).strip() if unit else None,
            str(device_class) if device_class else None)


def _describe(hass: HomeAssistant, entity_id: str) -> Dict[str, Any]:
    """An entity as a person knows it: name, unit, device, what it reads."""
    state = hass.states.get(entity_id)
    entry = _entry(hass, entity_id)
    unit, _device_class = _unit_and_class(hass, entity_id)
    device = None
    device_id = getattr(entry, "device_id", None)
    if device_id:
        try:
            found = dr.async_get(hass).async_get(device_id)
            device = getattr(found, "name_by_user", None) or getattr(found, "name", None)
        except Exception:  # noqa: BLE001 — a name is extra
            device = None
    name = (getattr(state, "attributes", None) or {}).get("friendly_name") \
        or getattr(entry, "name", None) or getattr(entry, "original_name", None)
    return {
        "entity_id": entity_id,
        "name": str(name) if name else entity_id,
        "unit": unit,
        "device": str(device) if device else None,
        "reads_now": str(state.state)[:24] if state is not None else None,
    }


def why_it_does_not_fit(hass: HomeAssistant, part: Part, entity_id: Any) -> Optional[str]:
    """None when ``entity_id`` fits ``part``; else the reason, in plain words.

    The setup form's rule: a power picker offers what the crawler reads as
    power (``power_sensor_ids``), the charge level picker a sensor of device
    class battery. SEM's own sensors are never an input."""
    if not isinstance(entity_id, str) or not valid_entity_id(entity_id.strip()):
        return f"'{entity_id}' is not an entity id."
    entity_id = entity_id.strip()
    entry = _entry(hass, entity_id)
    if hass.states.get(entity_id) is None and (
            entry is None or getattr(entry, "disabled_by", None)):
        return f"{entity_id} does not exist in Home Assistant."
    if not entity_id.startswith("sensor."):
        return f"{entity_id} is not a sensor."
    if is_sem_entity(hass, entity_id):
        return (f"{entity_id} is SEM's own sensor. Pick the sensor of the "
                "device itself.")
    unit, device_class = _unit_and_class(hass, entity_id)
    reads = f"{entity_id} reads {unit or 'no unit'}" + (
        f" (device class {device_class})" if device_class else "")
    if part.kind == "power":
        from .hardware_detection import power_sensor_ids
        if (unit and not is_power_unit(unit)) or entity_id not in power_sensor_ids(hass):
            return f"{reads}. {part.label} needs a power sensor in W or kW."
    elif part.kind == "soc":
        if unit != "%" or device_class != "battery":
            return (f"{reads}. {part.label} needs a sensor with device class "
                    "battery and unit %.")
    else:
        return f"{part.label} is not a pick a tool sets."
    return None


def _in_use(coordinator: Any, part: Part) -> Optional[Dict[str, Any]]:
    """The sensor SEM uses for a part today: the user's pick, else what the
    Energy settings gave (the setup form's ``_found_sources``)."""
    if not part.option:
        return None
    config = getattr(coordinator, "config", None) or {}
    picked = config.get(part.option)
    if isinstance(picked, str) and picked:
        return {"entity_id": picked, "from": "picked in SEM"}
    ed = _energy_config(coordinator)
    if ed is None:
        return None
    try:
        found = {
            "solar_production_sensor": getattr(ed, "solar_power", None),
            "grid_power_sensor": getattr(ed, "grid_import_power", None),
            "battery_power_sensor": getattr(ed, "battery_power", None),
            "battery_soc_sensor": one_battery_soc(ed),
        }.get(part.option)
    except Exception:  # noqa: BLE001
        found = None
    if isinstance(found, str) and found:
        return {"entity_id": found, "from": "Home Assistant's Energy settings"}
    return None


# ───────────────────────── candidates ─────────────────────────

def unknown_part(name: Any, parts=None) -> Dict[str, Any]:
    return {"error": f"SEM knows no part '{name}'.",
            "parts": list(parts if parts is not None else PARTS)}


def _charger_candidates(hass: HomeAssistant, coordinator: Any, part: Part) -> List[Dict[str, Any]]:
    report = getattr(coordinator, "_detection_report", None)
    rows = report.get("chargers") if isinstance(report, dict) else None
    out: List[Dict[str, Any]] = []
    for row in rows or []:
        hit = (row.get("mapped") or {}).get(part.role) if isinstance(row, dict) else None
        entity_id = hit.get("entity") if isinstance(hit, dict) else None
        if not isinstance(entity_id, str):
            continue
        charger = row.get("name") or row.get("unit") or "a charger"
        why = (f"SEM uses it for the charger {charger}." if row.get("configured")
               else f"Found on the charger {charger}, which is not set up yet.")
        out.append({**_describe(hass, entity_id), "why": why})
    return out[:_MAX_LISTED]


def sensor_candidates(hass: HomeAssistant, coordinator: Any, name: Any) -> Dict[str, Any]:
    """The sensors SEM's own detection proposes for one part. Sets nothing."""
    part = PARTS.get(str(name))
    if part is None:
        return unknown_part(name)
    if part.role:
        candidates = _charger_candidates(hass, coordinator, part)
    else:
        try:
            from .hardware_detection import propose_energy_sources
            hit = (propose_energy_sources(hass) or {}).get(part.proposal)
        except Exception:  # noqa: BLE001 — a proposal never breaks an answer
            hit = None
        candidates = []
        if isinstance(hit, dict) and isinstance(hit.get("entity"), str):
            candidates.append({
                **_describe(hass, hit["entity"]),
                "why": f"{hit.get('why') or 'found'} "
                       f"(integration {hit.get('domain') or 'unknown'})"})
    out: Dict[str, Any] = {
        "part": str(name), "label": part.label,
        "in_use": _in_use(coordinator, part),
        "candidates": candidates,
        "fits": f"{_FITS[part.kind]} Never one of SEM's own sensors.",
        "note": "SEM proposes; nothing is set.",
    }
    if not candidates:
        out["none"] = ("SEM's detection proposes no sensor for this. Ask the "
                       "user which sensor of the device it is.")
    if part.option:
        out["set_with"] = "SemSetSensor"
    else:
        out["set_by_hand"] = f"{part.why_not} The user sets it in {part.where}."
    return out


# ───────────────────────── set one pick ─────────────────────────

def _several(coordinator: Any, part: Part) -> Optional[str]:
    """The setup form offers no single pick where SEM sums several."""
    ed = _energy_config(coordinator)
    if ed is None:
        return None
    try:
        if (part.option == "solar_production_sensor"
                and len(getattr(ed, "solar_power_list", None) or []) > 1):
            return "This home has several solar sources"
        if part.option == "battery_power_sensor" and (
                len(battery_units(ed)) > 1 or getattr(ed, "battery_power_pairs", None)):
            return "This home has several battery sensors"
    except Exception:  # noqa: BLE001 — not known: no refusal on a guess
        return None
    return None


async def async_set_sensor(hass: HomeAssistant, entry: Any, coordinator: Any,
                           name: Any, entity_id: Any, context: Any = None) -> Dict[str, Any]:
    """Set SEM's sensor pick for one part. Returns ``set`` or ``error``.

    Everything is checked before the write. The write is the dashboard's
    own: the ``set_option`` action, which saves the option and reloads SEM."""
    part = PARTS.get(str(name))
    if part is None:
        return unknown_part(name, SETTABLE_PARTS)
    if not part.option:
        return {"error": f"No tool sets {part.label}. {part.why_not} "
                         f"The user sets it in {part.where}."}
    refusal = why_it_does_not_fit(hass, part, entity_id)
    if refusal:
        return {"error": refusal}
    entity_id = str(entity_id).strip()
    several = _several(coordinator, part)
    if several:
        return {"error": f"{several}; one sensor cannot stand for their sum. "
                         f"The user sets it in {part.where}."}
    config = getattr(coordinator, "config", None) or {}
    before = config.get(part.option) or None
    if before == entity_id:
        return {"set": False, "part": str(name), "entity_id": entity_id,
                "note": f"{part.label} is {entity_id} already. Nothing changed."}
    if entry is None or not hass.services.has_service(DOMAIN, "set_option"):
        return {"error": "SEM is not ready to save a setting. Try again in a minute."}
    await hass.services.async_call(
        DOMAIN, "set_option",
        {"options": {part.option: entity_id}, "entry_id": entry.entry_id},
        blocking=True, context=context)
    _LOGGER.info("(#1535) an assistant set %s to %s", part.option, entity_id)
    return {
        "set": True, "part": str(name), "label": part.label,
        "entity_id": entity_id, "was": before,
        "reloads": True,
        "note": ("Saved. SEM reloads now; its readings are back within a "
                 "minute. Then call SemReadings and check the number with "
                 f"the user. To undo, the user clears it in {part.where}."),
    }
