"""(#1522) Sensors that will go, and which of them this home still uses.

SEM will remove sensors that nothing in SEM reads: no card, no screen of the
SEM dashboard, no service, no user doc. A home's own automation, script,
dashboard or helper may still read one, or its Energy dashboard. So one
release before a sensor goes, that home is told: ONE Repair lists each such
sensor and where it is used. It goes away by itself once nothing uses them
any more.

Nothing is removed here. :data:`GOING_AWAY` is only the list.

How a use is found:

* the sensor's entity id comes from the entity registry, by unique id, so a
  renamed sensor is still found; a disabled one is skipped;
* automations and scripts: what Home Assistant itself says references the
  entity, and the entity id as a whole word anywhere in the config Home
  Assistant holds for each one (a template, a variable, a blueprint input);
* dashboards: every dashboard Home Assistant has loaded, read with the
  dashboard's own loader. The SEM dashboard does not count. A dashboard
  that cannot be read is skipped;
* the Energy dashboard: its settings, as Home Assistant's energy manager
  holds them;
* helpers and other integrations: the data and options of every config
  entry that is not SEM's own.

Not found: a template sensor written in YAML, and an automation or script
Home Assistant holds no config for (a YAML package it did not load).

Anything that cannot be asked (a component that is not loaded, an empty
registry, an error) counts as "not used there". Nothing here ever raises.
"""
from __future__ import annotations

import logging
import re
from typing import (
    Any, Callable, Dict, Iterable, Iterator, List, Mapping, NamedTuple, Optional,
    Pattern, Set, Tuple,
)

from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)

#: the release these sensors go in
GONE_IN = "2.5.0"
#: wait this long after Home Assistant has started before the first check
START_DELAY_S = 30
#: after the first check, a change arms one check this much later; changes
#: come in bursts (a start, a bulk edit) and one check answers them all
RECHECK_DELAY_S = 5
#: Home Assistant fires these when the user changes what the check reads
RECHECK_EVENTS = ("automation_reloaded", "script_reloaded", "lovelace_updated")
#: an entity registry change of one of these is watched too (and of SEM's own)
_WATCHED_PREFIXES = ("automation.", "script.")

AUTOMATION = "automation"
SCRIPT = "script"
DASHBOARD = "dashboard"
ENERGY = "energy"
HELPER = "helper"
#: a helper's name in the list is cut at this many characters
_TITLE_CHARS = 40


class GoingAway(NamedTuple):
    """One entity that will go: its platform, its entity key (the unique id
    is ``sem_<key>``) and the release it goes in."""

    platform: str
    key: str
    gone_in: str


_SENSOR_KEYS = (
    # money figures no screen shows; Home Assistant's Energy settings hold
    # the cost and the income of the grid
    "daily_grid_export_negative_kwh", "daily_grid_export_negative_cost",
    "daily_battery_grid_cost", "battery_stored_grid_share",
    "daily_self_consumption_value", "yearly_self_consumption_value",
    "daily_export_value", "yearly_export_value",
    "daily_feed_in_fees", "yearly_feed_in_fees",
    "daily_net_cost", "monthly_net_cost", "yearly_net_cost",
    "lifetime_grid_cost", "roi_annual_savings",
    # the battery's "sessions": worked out, shown nowhere
    "battery_session_type", "battery_session_energy",
    "battery_session_solar_share", "battery_session_cost",
    "battery_session_savings", "battery_session_duration",
)
#: (22.12.2026) Deliberately NOT here although nothing in SEM reads them:
#: what SEM alone knows and a home's own automation may act on — its status
#: and plan sensors (``grid_status``, ``charging_recommendation``,
#: ``loads_currently_shed``, ``tariff_next_cheap_start`` …), the forecast
#: and learning read-outs, the car's session and solar figures, and the
#: binary sensors. They cost almost no code and they are SEM's own answers.
#: The heat pump's kWh per month, per year and in total stay too: a device's
#: kWh counter is what the Energy dashboard needs.
_BINARY_SENSOR_KEYS: Tuple[str, ...] = ()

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
    """Every text in a config, keys included."""
    if isinstance(node, str):
        yield node
    elif isinstance(node, Mapping):
        for key, value in node.items():
            if isinstance(key, str):
                yield key
            yield from _strings(value)
    elif isinstance(node, (list, tuple, set, frozenset)):
        for value in node:
            yield from _strings(value)


def _word_pattern(entity_ids: Iterable[str]) -> Pattern[str]:
    """ONE pattern for all of this home's table entity ids, each as a whole
    word: ``sensor.sem_x`` is not found inside ``sensor.sem_x_2``."""
    wanted = sorted(set(entity_ids), key=len, reverse=True)
    return re.compile(
        r"(?<![A-Za-z0-9_])(" + "|".join(re.escape(e) for e in wanted)
        + r")(?![A-Za-z0-9_])")


def _named_in(node: Any, pattern: Pattern[str]) -> Set[str]:
    """The entity ids ``pattern`` finds in the texts of ``node``, walked once."""
    found: Set[str] = set()
    for text in _strings(node):
        if "." in text:
            found.update(pattern.findall(text))
    return found


def entities_in_configs(hass: Any, component: str, pattern: Pattern[str]) -> Set[str]:
    """The entity ids named anywhere in the configs Home Assistant holds for
    its automations or scripts: a template, a variable, a blueprint input.
    The reference lookup (:func:`_used_by`) reads none of those."""
    try:
        if component not in hass.config.components:
            return set()
        from .coordinator.old_mode_names import _loaded_configs
        return _named_in(_loaded_configs(hass, component), pattern)
    except Exception as err:  # noqa: BLE001 — unreadable is "not used there"
        _LOGGER.debug("going-away notice: %s configs not read: %s", component, err)
        return set()


def _loaded_dashboards(hass: Any) -> Dict[Any, Any]:
    """``url_path -> dashboard`` as Lovelace holds them (the default
    dashboard's path is None). Empty when Lovelace is not loaded."""
    data = hass.data.get("lovelace")
    dashboards = getattr(data, "dashboards", None)
    if dashboards is None and isinstance(data, dict):
        dashboards = data.get("dashboards")
    return dict(dashboards) if isinstance(dashboards, dict) else {}


async def entities_in_dashboards(hass: Any, pattern: Pattern[str]) -> Set[str]:
    """The entity ids a dashboard of this home names, anywhere in its config
    (a card's entity, a list, a template). The SEM dashboard does not count.
    A dashboard that fails to load is skipped."""
    found: Set[str] = set()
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
        found |= _named_in(config, pattern)
    return found


async def entities_in_energy(hass: Any, entity_ids: Iterable[str]) -> Set[str]:
    """The entity ids the Energy dashboard's settings hold as a value (a
    counter, a cost or a price entity)."""
    try:
        from .ha_energy_reader import _loaded_energy_manager
        manager = await _loaded_energy_manager(hass)
        wanted = set(entity_ids)
        return {text for text in _strings(getattr(manager, "data", None) or {})
                if text in wanted}
    except Exception as err:  # noqa: BLE001 — unreadable is "not used there"
        _LOGGER.debug("going-away notice: energy settings not read: %s", err)
        return set()


def entities_in_other_entries(hass: Any, pattern: Pattern[str]) -> Dict[str, List[str]]:
    """``entity_id -> titles`` of the config entries that name it in their
    data or options: a helper (a utility meter, a template, a group) or
    another integration. SEM's own entries are not read."""
    found: Dict[str, List[str]] = {}
    try:
        entries = list(hass.config_entries.async_entries())
    except Exception as err:  # noqa: BLE001 — unreadable is "not used there"
        _LOGGER.debug("going-away notice: config entries not listed: %s", err)
        return found
    for entry in entries:
        try:
            if entry.domain == DOMAIN:
                continue
            title = str(entry.title or "").strip()[:_TITLE_CHARS]
            for entity_id in _named_in((entry.data, entry.options), pattern):
                titles = found.setdefault(entity_id, [])
                if title not in titles:
                    titles.append(title)
        except Exception as err:  # noqa: BLE001 — one odd entry is skipped
            _LOGGER.debug("going-away notice: a config entry was not read: %s", err)
    return found


async def find_uses(
    hass: Any, entities: Optional[Dict[str, GoingAway]] = None,
) -> Dict[str, Tuple[GoingAway, List[str]]]:
    """``entity_id -> (entry, places)`` for every table entry this home
    uses. ``places`` holds "automation", "script", "dashboard", "energy" and
    one "helper: <name>" per helper (plain "helper" for one without a name).
    Every source is walked once, with one pattern for all the entity ids."""
    if entities is None:
        entities = going_away_entities(hass)
    if not entities:
        return {}
    pattern = _word_pattern(entities)
    in_text = {kind: entities_in_configs(hass, kind, pattern)
               for kind in (AUTOMATION, SCRIPT)}
    in_dashboards = await entities_in_dashboards(hass, pattern)
    in_energy = await entities_in_energy(hass, entities)
    in_entries = entities_in_other_entries(hass, pattern)
    uses: Dict[str, Tuple[GoingAway, List[str]]] = {}
    for entity_id, item in sorted(entities.items()):
        places = [kind for kind in (AUTOMATION, SCRIPT)
                  if entity_id in in_text[kind] or _used_by(hass, kind, entity_id)]
        if entity_id in in_dashboards:
            places.append(DASHBOARD)
        if entity_id in in_energy:
            places.append(ENERGY)
        places += [f"{HELPER}: {title}" if title else HELPER
                   for title in in_entries.get(entity_id, ())]
        if places:
            uses[entity_id] = (item, places)
    return uses


async def async_check_going_away(
    hass: Any, active: Optional[Callable[[], bool]] = None,
) -> Dict[str, List[str]]:
    """Find the uses and keep the one Repair in step with them: filed while
    a sensor that will go is used, deleted when none is. ``active``: asked
    before the Repair is touched; False (the entry was unloaded meanwhile)
    leaves it alone. Returns ``entity_id -> places``. Never raises."""
    try:
        from .coordinator import repair_issues
        entities = going_away_entities(hass)
        uses = await find_uses(hass, entities)
        found = {entity_id: places for entity_id, (_i, places) in uses.items()}
        named = "; ".join(f"{e}: {', '.join(p)}" for e, p in found.items())
        if active is not None and not active():
            outcome = "Repair left alone (SEM was unloaded)"
        elif uses:
            version = min((item.gone_in for item, _p in uses.values()),
                          key=_version_key)
            repair_issues.raise_sensors_going_away(
                hass, version=version, uses=list(found.items()))
            outcome = "Repair raised"
        else:
            repair_issues.clear_sensors_going_away(hass)
            outcome = "Repair cleared"
        _LOGGER.debug(
            "going-away notice: %d listed sensors here, %d in use%s, %s",
            len(entities), len(found), f" ({named})" if named else "", outcome)
        return found
    except Exception as err:  # noqa: BLE001 — a notice never stops SEM
        _LOGGER.debug("going-away notice: check failed: %s", err)
        return {}


def schedule_check(hass: Any, entry: Any) -> None:
    """Run the first check ``START_DELAY_S`` after Home Assistant has started
    (a reload of the entry counts as started). After that, a change to what
    the check reads arms ONE check ``RECHECK_DELAY_S`` later; a change while
    one is armed adds nothing, and a change before the first check does
    nothing. On unload the armed check is cancelled and the Repair deleted:
    the next start files it again if it is still true. Never per update
    cycle. Never raises."""
    try:
        from homeassistant.core import callback
        from homeassistant.helpers import entity_registry as er
        from homeassistant.helpers.event import async_call_later
        from homeassistant.helpers.start import async_at_started

        from .coordinator import repair_issues

        state: Dict[str, Any] = {"first_ran": False, "timer": None, "stopped": False}

        @callback
        def _run(_now: Any = None) -> None:
            state["timer"] = None
            state["first_ran"] = True
            hass.async_create_task(
                async_check_going_away(hass, active=lambda: not state["stopped"]),
                "sem going-away notice")

        @callback
        def _arm(delay: float) -> None:
            if state["stopped"] or state["timer"] is not None:
                return
            state["timer"] = async_call_later(hass, delay, _run)

        @callback
        def _started(_hass: Any = None) -> None:
            _arm(START_DELAY_S)

        @callback
        def _changed(_event: Any = None) -> None:
            if state["first_ran"]:
                _arm(RECHECK_DELAY_S)

        @callback
        def _ours_to_watch(data: Any) -> bool:
            """An automation or a script (made, changed, deleted: a delete in
            the UI fires no reload event), or one of SEM's own entities
            (enabled, disabled, renamed)."""
            entity_id = str(data.get("entity_id") or "")
            if entity_id.startswith(_WATCHED_PREFIXES):
                return True
            row = er.async_get(hass).async_get(entity_id)
            return row is not None and row.platform == DOMAIN

        @callback
        def _stop() -> None:
            state["stopped"] = True
            if state["timer"] is not None:
                state["timer"]()
                state["timer"] = None
            repair_issues.clear_sensors_going_away(hass)

        entry.async_on_unload(_stop)
        entry.async_on_unload(async_at_started(hass, _started))
        for event in RECHECK_EVENTS:
            entry.async_on_unload(hass.bus.async_listen(event, _changed))
        entry.async_on_unload(hass.bus.async_listen(
            er.EVENT_ENTITY_REGISTRY_UPDATED, _changed, event_filter=_ours_to_watch))
    except Exception as err:  # noqa: BLE001 — a notice never stops SEM
        _LOGGER.debug("going-away notice: not scheduled: %s", err)
