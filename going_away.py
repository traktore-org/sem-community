"""(#1522) Sensors that will go, and which of them this home still uses.

SEM will remove sensors that nothing in SEM reads: no card, no screen of the
SEM dashboard, no service, no user doc. A home's own automation, script or
dashboard may still read one. So one release before a sensor goes, that home
is told: ONE Repair lists each such sensor and where it is used. It goes
away by itself once nothing uses them any more.

Nothing is removed here. :data:`GOING_AWAY` is only the list.

How a use is found:

* the sensor's entity id comes from the entity registry, by unique id, so a
  renamed sensor is still found; a disabled one is skipped;
* automations and scripts: what Home Assistant itself says references the
  entity;
* dashboards: every dashboard Home Assistant has loaded, read with the
  dashboard's own loader. The SEM dashboard does not count. A dashboard
  that cannot be read is skipped.

Anything that cannot be asked (a component that is not loaded, an empty
registry, an error) counts as "not used there". Nothing here ever raises.
"""
from __future__ import annotations

import logging
import re
from typing import Any, Dict, Iterable, Iterator, List, NamedTuple, Set, Tuple

from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)

#: the release these sensors go in
GONE_IN = "2.5.0"
#: wait this long after Home Assistant has started before the first check
START_DELAY_S = 30
#: Home Assistant fires these when the user changes what the check reads
RECHECK_EVENTS = ("automation_reloaded", "script_reloaded", "lovelace_updated")

AUTOMATION = "automation"
SCRIPT = "script"
DASHBOARD = "dashboard"


class GoingAway(NamedTuple):
    """One entity that will go: its platform, its entity key (the unique id
    is ``sem_<key>``) and the release it goes in."""

    platform: str
    key: str
    gone_in: str


_SENSOR_KEYS = (
    # energy, cost, savings
    "daily_grid_export_negative_kwh", "daily_grid_export_negative_cost",
    "daily_battery_grid_cost", "battery_stored_grid_share",
    "daily_self_consumption_value", "yearly_self_consumption_value",
    "daily_export_value", "yearly_export_value",
    "daily_feed_in_fees", "yearly_feed_in_fees",
    "daily_net_cost", "monthly_net_cost", "yearly_net_cost",
    "lifetime_grid_cost", "roi_annual_savings",
    "heat_pump_energy_month", "heat_pump_energy_year",
    "heat_pump_energy_total", "heat_pump_energy_shifted_today",
    "session_cost", "session_duration",
    "battery_session_type", "battery_session_energy",
    "battery_session_solar_share", "battery_session_cost",
    "battery_session_savings", "battery_session_duration",
    "lifetime_ev_solar",
    # forecast
    "forecast_peak_power_today_w", "forecast_peak_time_today",
    "forecast_surplus_kwh", "predicted_surplus_window",
    # plan, state
    "grid_status", "solar_charging_status", "night_charging_status",
    "battery_priority_status", "loads_currently_shed",
    "charging_recommendation", "night_window_hours",
    "tariff_next_cheap_start", "energy_tip_category",
    # device status
    "ev_taper_trend", "ev_charger_count",
    # learned
    "forecast_corrected_today", "forecast_history_days",
    "pv_degradation_trend", "predictor_training_status",
    "predictor_model_accuracy",
)
_BINARY_SENSOR_KEYS = (
    "battery_discharging", "grid_export_active",
    "forecast_available", "tariff_is_dynamic",
)

#: Every entity that will go. A key belongs here only when no SEM card, no
#: screen of the SEM dashboard, no service and no user doc names it
#: (tests/test_1522_going_away_notice.py checks each one).
GOING_AWAY: Tuple[GoingAway, ...] = (
    *(GoingAway("sensor", key, GONE_IN) for key in _SENSOR_KEYS),
    *(GoingAway("binary_sensor", key, GONE_IN) for key in _BINARY_SENSOR_KEYS),
)


def _version_key(version: str) -> Tuple[int, ...]:
    return tuple(int(n) for n in re.findall(r"\d+", str(version)))


def going_away_entities(hass: Any) -> Dict[str, GoingAway]:
    """``entity_id -> entry`` for the table entries this home has, as the
    entity registry names them now. Disabled entities are left out. Empty
    when the registry cannot be read."""
    out: Dict[str, GoingAway] = {}
    try:
        from homeassistant.helpers import entity_registry as er
        registry = er.async_get(hass)
        # both unique-id forms SEM has used (entity_sweep.key_of)
        heads = ["sem_"]
        heads += [f"{e.entry_id}_" for e in hass.config_entries.async_entries(DOMAIN)]
        for item in GOING_AWAY:
            for head in heads:
                entity_id = registry.async_get_entity_id(
                    item.platform, DOMAIN, head + item.key)
                if not entity_id:
                    continue
                row = registry.async_get(entity_id)
                if row is None or row.disabled_by is not None:
                    continue
                out[entity_id] = item
    except Exception as err:  # noqa: BLE001 — no registry is "this home has none"
        _LOGGER.debug("going-away notice: entity registry not read: %s", err)
    return out


def _used_by(hass: Any, component: str, entity_id: str) -> bool:
    """Does an automation or a script reference ``entity_id``? Home
    Assistant's own answer; False when it cannot be asked."""
    try:
        if component not in hass.config.components:
            return False
        if component == AUTOMATION:
            from homeassistant.components.automation import automations_with_entity
            return bool(automations_with_entity(hass, entity_id))
        from homeassistant.components.script import scripts_with_entity
        return bool(scripts_with_entity(hass, entity_id))
    except Exception as err:  # noqa: BLE001 — unreadable is "not used there"
        _LOGGER.debug("going-away notice: %ss not read for %s: %s",
                      component, entity_id, err)
        return False


def _strings(node: Any) -> Iterator[str]:
    """Every text in a dashboard config, keys included."""
    if isinstance(node, str):
        yield node
    elif isinstance(node, dict):
        for key, value in node.items():
            if isinstance(key, str):
                yield key
            yield from _strings(value)
    elif isinstance(node, (list, tuple)):
        for value in node:
            yield from _strings(value)


def _loaded_dashboards(hass: Any) -> Dict[Any, Any]:
    """``url_path -> dashboard`` as Lovelace holds them (the default
    dashboard's path is None). Empty when Lovelace is not loaded."""
    data = hass.data.get("lovelace")
    dashboards = getattr(data, "dashboards", None)
    if dashboards is None and isinstance(data, dict):
        dashboards = data.get("dashboards")
    return dict(dashboards) if isinstance(dashboards, dict) else {}


async def entities_in_dashboards(hass: Any, entity_ids: Iterable[str]) -> Set[str]:
    """Which of ``entity_ids`` a dashboard of this home names, anywhere in
    its config (a card's entity, a list, a template). The SEM dashboard does
    not count. A dashboard that fails to load is skipped."""
    wanted = sorted(set(entity_ids), key=len, reverse=True)
    found: Set[str] = set()
    if not wanted:
        return found
    pattern = re.compile(
        r"(?<![A-Za-z0-9_])(" + "|".join(re.escape(e) for e in wanted)
        + r")(?![A-Za-z0-9_])")
    try:
        dashboards = _loaded_dashboards(hass)
        from .features.dashboard_generator import sem_dashboard_path
        own = sem_dashboard_path(hass)
    except Exception as err:  # noqa: BLE001 — no Lovelace is "no dashboard uses it"
        _LOGGER.debug("going-away notice: dashboards not listed: %s", err)
        return found
    for url_path, dashboard in dashboards.items():
        if own is not None and url_path == own:
            continue
        try:
            config = await dashboard.async_load(False)
        except Exception as err:  # noqa: BLE001 — empty, broken or YAML gone: skip it
            _LOGGER.debug("going-away notice: dashboard %s not read: %s",
                          url_path or "default", err)
            continue
        for text in _strings(config):
            if "." in text:
                found.update(pattern.findall(text))
    return found


async def find_uses(hass: Any) -> Dict[str, Tuple[GoingAway, List[str]]]:
    """``entity_id -> (entry, places)`` for every table entry this home
    uses; ``places`` holds "automation", "script", "dashboard"."""
    entities = going_away_entities(hass)
    if not entities:
        return {}
    in_dashboards = await entities_in_dashboards(hass, entities)
    uses: Dict[str, Tuple[GoingAway, List[str]]] = {}
    for entity_id, item in sorted(entities.items()):
        places = [kind for kind in (AUTOMATION, SCRIPT)
                  if _used_by(hass, kind, entity_id)]
        if entity_id in in_dashboards:
            places.append(DASHBOARD)
        if places:
            uses[entity_id] = (item, places)
    return uses


async def async_check_going_away(hass: Any) -> Dict[str, List[str]]:
    """Find the uses and keep the one Repair in step with them: filed while
    a sensor that will go is used, deleted when none is. Returns
    ``entity_id -> places``. Never raises."""
    try:
        from .coordinator import repair_issues
        uses = await find_uses(hass)
        if uses:
            version = min((item.gone_in for item, _p in uses.values()),
                          key=_version_key)
            repair_issues.raise_sensors_going_away(
                hass, version=version,
                uses=[(entity_id, places) for entity_id, (_i, places) in uses.items()])
        else:
            repair_issues.clear_sensors_going_away(hass)
        return {entity_id: places for entity_id, (_i, places) in uses.items()}
    except Exception as err:  # noqa: BLE001 — a notice never stops SEM
        _LOGGER.debug("going-away notice: check failed: %s", err)
        return {}


def schedule_check(hass: Any, entry: Any) -> None:
    """Run the check once Home Assistant has started (a reload of the entry
    counts as started), and again when automations, scripts or a dashboard
    change. Never per update cycle. Never raises."""
    try:
        from homeassistant.core import callback
        from homeassistant.helpers.event import async_call_later
        from homeassistant.helpers.start import async_at_started

        @callback
        def _check(_arg: Any = None) -> None:
            hass.async_create_task(
                async_check_going_away(hass), "sem going-away notice")

        @callback
        def _started(_hass: Any = None) -> None:
            entry.async_on_unload(async_call_later(hass, START_DELAY_S, _check))

        entry.async_on_unload(async_at_started(hass, _started))
        for event in RECHECK_EVENTS:
            entry.async_on_unload(hass.bus.async_listen(event, _check))
    except Exception as err:  # noqa: BLE001 — a notice never stops SEM
        _LOGGER.debug("going-away notice: not scheduled: %s", err)
