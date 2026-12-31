"""(#1379) How SEM is set up: ONE reading for the AI tool and the dashboard.

``setup_facts`` is the shared, synchronous reading (``llm.build_setup_status``
adds the version and translated repair titles on top). ``build_setup_checklist``
turns the same facts into the first-run checklist the Home card draws; the
coordinator publishes it on the charger-control diag sensor, so no new entity
exists. Nothing here writes or derives a decision.

(#1535) ``describe_checklist`` says each item in words: what it is and, when
it is open, the next step. The AI tool reads it; the screen can use the same
texts later. English for now.
"""
from __future__ import annotations

import logging
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er, issue_registry as ir
from homeassistant.helpers.translation import async_get_translations

from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)

# Integrations that only compute or relabel; they name no hardware.
_NOT_HARDWARE = frozenset({DOMAIN, "template", "utility_meter", "derivative",
                           "integration", "group", "min_max"})


#: (#1535) the longest name or reason a tool hands to an assistant
TEXT_LIMIT = 80


def plain_text(value: Any, limit: int = TEXT_LIMIT) -> str:
    """(#1535) A text a user or an integration wrote, as an assistant gets
    it: one line, at most ``limit`` characters. Every name, title and reason
    a tool hands to an assistant goes through here, so a long or many-line
    name cannot pass as an instruction."""
    text = " ".join(str(value).split())
    return text if len(text) <= limit else text[:limit - 1].rstrip() + "…"


def open_issues(hass: HomeAssistant) -> list[ir.IssueEntry]:
    reg = ir.async_get(hass)
    # ``active``: after a restart Home Assistant keeps a Repair of the last run
    # as an inactive entry with no text, until SEM raises it again. It is no
    # open point: the setup list showed it as a raw code.
    return [i for i in reg.issues.values()
            if i.domain == DOMAIN and i.active and not i.dismissed_version]


async def issue_titles(hass: HomeAssistant, issues: list[ir.IssueEntry]) -> list[str]:
    if not issues:
        return []
    texts = await async_get_translations(
        hass, hass.config.language, "issues", [DOMAIN])
    prefix = f"component.{DOMAIN}.issues."
    return [_fill(texts.get(f"{prefix}{i.translation_key}.title") or i.issue_id,
                  i.translation_placeholders) for i in issues]


class _Quiet(dict[str, Any]):
    """Unknown placeholder: leave the word, drop the braces (#1321)."""

    def __missing__(self, key: str) -> str:
        return key


def _fill(title: str, placeholders: dict[str, Any] | None) -> str:
    """Fill {name} the way HA's Repairs does, so no braces reach the user."""
    try:
        return title.format_map(_Quiet(placeholders or {}))
    except (ValueError, IndexError, KeyError):
        return title.replace("{", "").replace("}", "")


def forecast_part(coordinator: Any) -> dict[str, Any]:
    reader = getattr(coordinator, "_forecast_reader", None)
    out: dict[str, Any] = {"in_use": getattr(reader, "source", None)}
    try:
        rec = coordinator.source_recommendation()
    except Exception:  # noqa: BLE001 — advice is optional
        rec = None
    if rec:
        out["recommended"] = rec.get("source")
    return out


def tariff_configured(config: dict[str, Any]) -> bool:
    """A dynamic or calendar tariff, or a price the owner typed in."""
    if config.get("tariff_mode", "static") != "static":
        return True
    return config.get("electricity_import_rate") is not None


def setup_facts(hass: HomeAssistant, coordinator: Any) -> dict[str, Any]:
    """The reading both surfaces share. Reads only."""
    chargers = coordinator.config.get("ev_chargers") or []
    return {
        "watch_only": bool(getattr(coordinator, "_observer_mode", False)),
        "chargers": chargers,
        "forecast_source": forecast_part(coordinator),
        "tariff_configured": tariff_configured(coordinator.config),
        "issues": open_issues(hass),
        "battery_grid_charge": grid_charge_part(hass, coordinator),
    }


# (#1362) how SEM may start a grid charge: the keys a user sets, and — when
# none is set — the selects on the battery's own device(s), so an assistant
# can name the one to pick. Read only; the user sets it.
_GRID_CHARGE_KEYS = ("battery_charge_select_entity", "battery_charge_select_option",
                     "battery_force_charge_switch", "battery_target_soc_entity")
_MAX_SELECTS, _MAX_OPTIONS = 6, 12


def grid_charge_part(hass: HomeAssistant, coordinator: Any) -> dict[str, Any]:
    cfg = getattr(coordinator, "config", None) or {}
    setting = {k: str(cfg.get(k) or "") or None for k in _GRID_CHARGE_KEYS}
    configured = bool(setting["battery_charge_select_entity"] and setting["battery_charge_select_option"]) \
        or bool(setting["battery_force_charge_switch"])
    out: dict[str, Any] = {"configured": configured,
                           "where": "Configuration tab, All settings, Battery control",
                           **{k: v for k, v in setting.items() if v}}
    if configured:
        return out
    ed = getattr(getattr(coordinator, "_sensor_reader", None), "_energy_dashboard_config", None)
    try:
        from .ha_energy_reader import battery_units
        units = [u for u in battery_units(ed) if isinstance(u, str) and u]
    except Exception:  # noqa: BLE001 — a half-started SEM has none yet
        units = []
    reg = er.async_get(hass)
    devices: set[Any]
    devices = {getattr(reg.async_get(u), "device_id", None) for u in units} - {None}
    found: list[Any]
    found = []
    for dev in devices:
        for e in er.async_entries_for_device(reg, dev):
            if e.domain not in ("select", "input_select") or len(found) >= _MAX_SELECTS:
                continue
            st = hass.states.get(e.entity_id)
            opts = (st.attributes.get("options") if st else None) or []
            if opts:
                found.append({"entity": e.entity_id,
                              "name": (st.attributes.get("friendly_name") if st else None) or e.entity_id,
                              "current": st.state if st else None,
                              "options": [str(o) for o in opts][:_MAX_OPTIONS]})
    out["selects_on_battery_device"] = found
    return out


def _hardware_domains(hass: HomeAssistant, coordinator: Any) -> list[str]:
    """Integrations behind the entities SEM reads (what the crawler found)."""
    # (#1379) only what SEM reads as solar, grid and battery power: the
    # whole configured list also holds helpers, price and weather sources
    ed = getattr(getattr(coordinator, "_sensor_reader", None), "_energy_dashboard_config", None)
    eids = []
    for attr in ("solar_power", "grid_import_power", "grid_export_power", "grid_power",
                 "battery_power", "battery_power_from", "battery_power_to",
                 "grid_power_from", "grid_power_to"):
        v = getattr(ed, attr, None)
        if isinstance(v, str) and v:
            eids.append(v)
    # one entity per battery, combined sensors and pairs alike (#1171)
    from .ha_energy_reader import battery_units
    eids.extend(v for v in battery_units(ed) if isinstance(v, str) and v)
    if not eids:
        return []
    reg = er.async_get(hass)
    found = {getattr(reg.async_get(e), "platform", None) for e in eids}
    return sorted(p for p in found if isinstance(p, str) and p not in _NOT_HARDWARE)


def _detected_charger(coordinator: Any) -> str | None:
    """A charger the crawler found that SEM does not drive yet (same report
    the Configuration card's Detected hardware section draws)."""
    report = getattr(coordinator, "_detection_report", None)
    if not isinstance(report, dict):
        return None
    for row in report.get("chargers") or []:
        if isinstance(row, dict) and not row.get("configured"):
            return str(row.get("unit") or row.get("platform") or "")
    return None


def _item(key: str, done: bool, **extra: Any) -> dict[str, Any]:
    return {"key": key, "done": bool(done), **extra}


async def build_setup_checklist(hass: HomeAssistant, coordinator: Any) -> dict[str, Any]:
    """The first-run checklist. ``must_open`` is the only thing that keeps it
    on screen after SEM took control: a detected charger not yet set up."""
    facts = setup_facts(hass, coordinator)
    hardware = _hardware_domains(hass, coordinator)
    detected = _detected_charger(coordinator)
    configured = len(facts["chargers"])
    titles = await issue_titles(hass, facts["issues"])
    from .coordinator.battery_adapters.hold_select import refused_hold_option
    refused = refused_hold_option(coordinator.config)
    items = [
        _item("hardware", bool(hardware), brands=hardware),
        _item("dashboard", True),
        _item("charger", configured > 0, count=configured,
              detected=None if configured else detected),
        _item("forecast", bool(facts["forecast_source"].get("in_use")),
              recommended=facts["forecast_source"].get("recommended")),
        _item("price", facts["tariff_configured"]),
    ]
    return {
        "watch_only": facts["watch_only"],
        "items": items,
        "done": sum(1 for i in items if i["done"]),
        "total": len(items),
        "must_open": bool(detected) and configured == 0,
        "repairs": {"count": len(titles), "first": titles[0] if titles else None,
                    "titles": titles},
        # (#1544) the hold option SEM refuses: its settings row says why
        **({"hold_option_refused": refused[1]} if refused else {}),
    }


# (#1535) Each item in words. ``what`` by state; ``next_step`` names the page
# and the field a person opens, or the tool that can do the step. One place
# for the AI tool and (later) the screen. English for now; translated later.
_ENERGY_SETTINGS = "Home Assistant's Energy settings (Settings › Dashboards › Energy)"
CHECKLIST_TEXTS: dict[str, dict[str, str]] = {
    "hardware": {
        "done": "SEM reads solar, grid or battery power from: {brands}.",
        "open": "SEM reads no solar, grid or battery power yet.",
        "next_step": (
            "Add solar, grid and battery in " + _ENERGY_SETTINGS + ", then "
            "reload SEM (Settings › Devices & services › SEM). Or call "
            "SemSensorCandidates for solar_power, grid_power and "
            "battery_power, and set a sensor with SemSetSensor."),
    },
    "dashboard": {
        "done": "The SEM dashboard is there.",
        "open": "The SEM dashboard is missing.",
        "next_step": (
            "In Developer tools › Actions run "
            "solar_energy_management.generate_dashboard."),
    },
    "charger": {
        "done": "Car chargers set up: {count}.",
        "open": "No car charger is set up. Skip this without a charger.",
        "found": "SEM found the charger {detected}. It is not set up yet.",
        "next_step": (
            "On the SEM dashboard open System › Chargers › Add charger and "
            "check each field. The charger's own integration must be in "
            "Home Assistant first (Settings › Devices & services)."),
    },
    "forecast": {
        "done": "A solar forecast is in use.",
        "open": "No solar forecast yet. SEM plans better with one.",
        "next_step": (
            "Add a solar forecast integration in Settings › Devices & "
            "services › Add integration. Then set Solar forecast source in "
            "System › What SEM reads on the SEM dashboard."),
    },
    "price": {
        "done": "An electricity price is set.",
        "open": "No electricity price yet. SEM needs one for costs and cheap hours.",
        "next_step": (
            "On the SEM dashboard open System › How I pay. Set Tariff mode "
            "and Buy price, or pick a Buy price sensor."),
    },
}


def describe_checklist(checklist: dict[str, Any]) -> list[dict[str, Any]]:
    """Each checklist item as ``key``, ``done``, a one-line ``what`` and,
    while it is open, a ``next_step`` a person can follow."""
    out: list[dict[str, Any]] = []
    for item in checklist.get("items") or []:
        if not isinstance(item, dict):
            continue
        key, done = str(item.get("key")), bool(item.get("done"))
        texts = CHECKLIST_TEXTS.get(key, {})
        state = "done" if done else "open"
        if key == "charger" and not done and item.get("detected"):
            state = "found"
        fill = {**item, "brands": plain_text(", ".join(
            str(b) for b in item.get("brands") or []) or "-")}
        if item.get("detected"):
            fill["detected"] = plain_text(item["detected"])
        row: dict[str, Any] = {
            "key": key, "done": done,
            "what": _fill(texts.get(state) or key, fill)}
        if not done and texts.get("next_step"):
            row["next_step"] = texts["next_step"]
            if key == "forecast" and item.get("recommended"):
                row["next_step"] += f" SEM suggests {plain_text(item['recommended'], 40)}."
        out.append(row)
    return out
