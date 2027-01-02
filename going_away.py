"""(#1522, #1528, #1529) What will go, and which of it this home still uses.

SEM will remove sensors that nothing in SEM reads: no card, no screen of the
SEM dashboard, no service, no user doc. A home's own automation, script,
dashboard or helper may still read one, or its Energy dashboard. So one
release before a sensor goes, that home is told: ONE Repair lists each such
sensor and where it is used. It goes away by itself once nothing uses them
any more.

(#1529) Two more kinds of thing go the same way, each with its own Repair:

* a feature that is off by default: the home is told when it has switched
  the feature on, by the name SEM shows for it;
* an action nothing in SEM calls: the home is told when an automation, a
  script or a dashboard of its own names ``solar_energy_management.<action>``.

(#1528) A fourth kind: a setting no screen shows, which only the
``set_option`` action can change. The home is told when it holds another
value than SEM's own, with that value.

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

An action is searched for as a whole word in the same automation, script
and dashboard configs. A feature and a setting are read from SEM's own
config entry.

Not found: a template sensor written in YAML, and an automation or script
Home Assistant holds no config for (a YAML package it did not load).

Anything that cannot be asked (a component that is not loaded, an empty
registry, an error) counts as "not used there". Nothing here ever raises.
"""
from __future__ import annotations

import json
import logging
import os
import re
from typing import (
    Any, Callable, Dict, Iterable, Iterator, List, Mapping, NamedTuple, Optional,
    Pattern, Set, Tuple,
)

from .const import DOMAIN
from .coordinator.battery_adapters import (
    HIDDEN_SETTINGS as _ADAPTER_SETTINGS, REMOVED_SETTINGS as _ADAPTER_REMOVED,
)

_LOGGER = logging.getLogger(__name__)

#: the release everything in the table goes in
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

#: the four kinds of table entry; each has its own Repair
KIND_SENSOR = "sensor"
KIND_FEATURE = "feature"
KIND_ACTION = "action"
KIND_SETTING = "setting"

#: where a feature is "used": it is switched on
SWITCHED_ON = "on"
#: where a setting is "used": this home holds another value than SEM's own
CHANGED = "changed"
AUTOMATION = "automation"
SCRIPT = "script"
DASHBOARD = "dashboard"
ENERGY = "energy"
HELPER = "helper"
#: a helper's name in the list is cut at this many characters
_TITLE_CHARS = 40


class GoingAway(NamedTuple):
    """One thing that will go, and the release it goes in.

    A sensor: its platform and its entity key (the unique id is
    ``sem_<key>``).

    A feature: ``platform`` is what switches it on ("switch", "select" or
    "option"), ``key`` the option SEM stores that under, ``on`` the stored
    values that mean on (empty: any true value), ``name`` what SEM calls the
    feature today, in English, and ``label`` where that name is held in the
    home's language (``entity.…`` / ``options.…``: Home Assistant's
    translations of SEM; ``dashboard.<key>``: the SEM dashboard's texts).

    An action: ``platform`` is "action", ``key`` the action's name.

    A setting: ``platform`` is "option", ``key`` the option SEM stores it
    under and ``default`` the value SEM uses when nothing is stored.
    ``default`` None: SEM works the value out itself, so every stored value
    counts as changed, and ``name`` says what SEM uses."""

    platform: str
    key: str
    gone_in: str
    kind: str = KIND_SENSOR
    name: str = ""
    label: str = ""
    on: Tuple[Any, ...] = ()
    default: Any = None


#: (#1522) Empty now: the 21 sensors that stood here are gone (15 money
#: figures no screen showed, and six figures of the battery's "sessions").
#: The entity sweep takes their registry rows at setup, and
#: ``docs/TROUBLESHOOTING.md`` lists their names. The next sensor that will
#: go is named here one release ahead.
_SENSOR_KEYS: Tuple[str, ...] = ()
#: (22.12.2026) Deliberately NOT here although nothing in SEM reads them:
#: what SEM alone knows and a home's own automation may act on — its status
#: and plan sensors (``grid_status``, ``charging_recommendation``,
#: ``loads_currently_shed``, ``tariff_next_cheap_start`` …), the forecast
#: and learning read-outs, the car's session and solar figures, and the
#: binary sensors. They cost almost no code and they are SEM's own answers.
#: The heat pump's kWh per month, per year and in total stay too: a device's
#: kWh counter is what the Energy dashboard needs.
_BINARY_SENSOR_KEYS: Tuple[str, ...] = ()

#: (#1529) Features that are off until a home switches them on. Each is on
#: when the option reads true (the select: one of its two "on" options).
#: A flip of the select is stored without a reload; the other
#: two reload SEM (tests/test_1529_features_going_away.py checks each key,
#: its default and its name).
_FEATURES: Tuple[GoingAway, ...] = (
)

#: (#1529) Actions nothing in SEM calls: no card, no screen of the SEM
#: dashboard, no other code, and no user doc tells a home to call them.
_ACTION_KEYS: Tuple[str, ...] = ()

#: (#1528) Empty now: the 16 settings that stood here are gone (control
#: numbers no screen showed; ``REMOVED_SETTINGS`` names them, and
#: ``docs/TROUBLESHOOTING.md`` lists them). The next setting that will go
#: is named here one release ahead, as ``(key, SEM's own value)``. A brand
#: adapter's own join them from ``coordinator/battery_adapters`` (a generic
#: file names no brand).
_SETTINGS: Tuple[Tuple[str, Any], ...] = ()
#: (#1528) Settings SEM works out itself, as ``(key, what SEM uses)``.
_SETTINGS_WORKED_OUT: Tuple[Tuple[str, str], ...] = ()

#: (#1528) Settings that are gone. The entry migration takes a stored one
#: out, and the ``set_option`` action refuses it. A brand adapter's own
#: join them in :func:`removed_settings`.
REMOVED_SETTINGS: Tuple[str, ...] = (
    "battery_forecast_confidence",
    "battery_planning_window_hours",
    "battery_precharge_trigger_minute",
    "battery_replan_on_ev_change",
    "battery_replan_soc_deviation",
    "daily_home_consumption_estimate",
    "ev_deep_deficit_grace_sec",
    "ev_max_reenable_attempts",
    "ev_min_block_minutes",
    "ev_min_change_amps",
    "ev_min_change_interval_sec",
    "ev_ramp_rate_amps",
    "ev_surplus_smooth_window",
    "forecast_pessimism",
    "peak_hysteresis",
)


def removed_settings() -> Tuple[str, ...]:
    """Every setting that is gone, the brand adapters' own too."""
    return (*REMOVED_SETTINGS, *_ADAPTER_REMOVED)


#: Everything that will go. A sensor belongs here only when no SEM card, no
#: screen of the SEM dashboard, no service and no user doc names it
#: (tests/test_1522_going_away_notice.py checks each one).
GOING_AWAY: Tuple[GoingAway, ...] = (
    *(GoingAway("sensor", key, GONE_IN) for key in _SENSOR_KEYS),
    *(GoingAway("binary_sensor", key, GONE_IN) for key in _BINARY_SENSOR_KEYS),
    *_FEATURES,
    *(GoingAway("action", key, GONE_IN, KIND_ACTION) for key in _ACTION_KEYS),
    *(GoingAway("option", key, GONE_IN, KIND_SETTING, default=default)
      for key, default in (*_SETTINGS, *_ADAPTER_SETTINGS)),
    *(GoingAway("option", key, GONE_IN, KIND_SETTING, name=uses)
      for key, uses in _SETTINGS_WORKED_OUT),
)


def of_kind(kind: str) -> Tuple[GoingAway, ...]:
    """The table's entries of one kind."""
    return tuple(item for item in GOING_AWAY if item.kind == kind)


def action_name(item: GoingAway) -> str:
    """An action as a config names it: ``solar_energy_management.<name>``."""
    return f"{DOMAIN}.{item.key}"


def _version_key(version: str) -> Tuple[int, ...]:
    return tuple(int(n) for n in re.findall(r"\d+", str(version)))


def going_away_entities(hass: Any) -> Dict[str, GoingAway]:
    """``entity_id -> entry`` for the table's sensors this home has, as the
    entity registry names them now. Disabled entities are left out. Empty
    when the registry cannot be read."""
    out: Dict[str, GoingAway] = {}
    try:
        from homeassistant.helpers import entity_registry as er
        registry = er.async_get(hass)
        # both unique-id forms SEM has used (entity_sweep.key_of)
        heads = ["sem_"]
        heads += [f"{e.entry_id}_" for e in hass.config_entries.async_entries(DOMAIN)]
        for item in of_kind(KIND_SENSOR):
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
    """ONE pattern for all of this home's table entity ids and the table's
    action names, each as a whole word: ``sensor.sem_x`` is not found inside
    ``sensor.sem_x_2``."""
    wanted = sorted(set(entity_ids), key=len, reverse=True)
    return re.compile(
        r"(?<![A-Za-z0-9_])(" + "|".join(re.escape(e) for e in wanted)
        + r")(?![A-Za-z0-9_])")


def _named_in(node: Any, pattern: Pattern[str]) -> Set[str]:
    """The entity ids and action names ``pattern`` finds in the texts of
    ``node``, walked once."""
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


def _own_config(hass: Any) -> Dict[str, Any]:
    """What SEM's own config entry holds, the way the code reads it: options
    over data. A disabled entry is skipped."""
    config: Dict[str, Any] = {}
    for entry in hass.config_entries.async_entries(DOMAIN):
        if getattr(entry, "disabled_by", None) is not None:
            continue
        for key, value in {**(entry.data or {}), **(entry.options or {})}.items():
            config.setdefault(key, value)
    return config


def features_on(hass: Any) -> List[GoingAway]:
    """(#1529) The table's features this home has switched on, read from
    SEM's own config entry the way the code reads them: options over data,
    a missing key is off. Empty when the entry cannot be read."""
    try:
        config = _own_config(hass)
        return [item for item in of_kind(KIND_FEATURE)
                if (config.get(item.key) in item.on if item.on
                    else bool(config.get(item.key, False)))]
    except Exception as err:  # noqa: BLE001 — unreadable is "nothing is on"
        _LOGGER.debug("going-away notice: SEM's options not read: %s", err)
        return []


def _is_own_value(stored: Any, default: Any) -> bool:
    """True when ``stored`` is SEM's own value as a number (``5``, ``5.0``).
    A switch counts the way the code reads it: by truth. Text is never SEM's
    own value, not even ``"5"``: some readers take the stored value as it
    is. Nor is a number too large to compare, or NaN."""
    if isinstance(default, bool):
        return bool(stored) is default
    if isinstance(stored, (str, bytes)):
        return False
    try:
        number = float(stored)
    except (TypeError, ValueError, OverflowError):
        return False
    return abs(number - float(default)) < 1e-9


def settings_changed(hass: Any) -> List[Tuple[GoingAway, Any]]:
    """(#1528) The table's settings this home holds with another value than
    SEM's own, each with the value it holds. Read like :func:`features_on`.
    A key that is not stored is not changed. A key stored empty (null) IS
    changed where SEM has one value of its own: the readers take the stored
    null, not that value. Where SEM works the value out, null means "work
    it out" and is not changed. Empty when the entry cannot be read."""
    try:
        config = _own_config(hass)
        found: List[Tuple[GoingAway, Any]] = []
        for item in of_kind(KIND_SETTING):
            if item.key not in config:
                continue
            stored = config[item.key]
            if item.default is None:
                if stored is not None:
                    found.append((item, stored))
            elif not _is_own_value(stored, item.default):
                found.append((item, stored))
        return found
    except Exception as err:  # noqa: BLE001 — unreadable is "nothing changed"
        _LOGGER.debug("going-away notice: SEM's settings not read: %s", err)
        return []


def _shown(value: Any) -> str:
    """A value the way the ``set_option`` action takes it: ``true``, ``4``,
    ``0.8``. No word of any language."""
    try:
        return json.dumps(value, ensure_ascii=False)
    except (TypeError, ValueError):
        pass
    try:
        return str(value)
    except (TypeError, ValueError):   # a number too long to write out
        return "?"


def setting_line(item: GoingAway, stored: Any) -> Tuple[str, str, str]:
    """(#1528) One row of the settings Repair: the key, the value this home
    holds and the value SEM uses instead."""
    return item.key, _shown(stored), item.name or _shown(item.default)


def _dashboard_text(key: str, language: str) -> Optional[str]:
    """A text of the SEM dashboard in ``language`` (then its base language).
    Blocking I/O; None when there is none."""
    path = os.path.join(os.path.dirname(__file__), "dashboard", "translations.json")
    with open(path, encoding="utf-8") as handle:
        tables = json.load(handle)
    for lang in (language, language.split("-")[0]):
        text = (tables.get(lang) or {}).get(key)
        if isinstance(text, str) and text:
            return text
    return None


async def feature_names(hass: Any, features: Iterable[GoingAway]) -> Dict[str, str]:
    """(#1529) ``key -> name`` of each feature as this home sees it: the
    name of its switch, select or settings row in Home Assistant's language.
    The English name of the table when that cannot be read."""
    features = list(features)
    names = {item.key: item.name for item in features}
    try:
        from homeassistant.helpers.translation import async_get_translations
        language = str(getattr(hass.config, "language", None) or "en")
        tables: Dict[str, Mapping[str, Any]] = {}
        for item in features:
            source, _, rest = item.label.partition(".")
            if source == "dashboard":
                text = await hass.async_add_executor_job(
                    _dashboard_text, rest, language)
            else:
                if source not in tables:
                    tables[source] = await async_get_translations(
                        hass, language, source, [DOMAIN])
                text = tables[source].get(f"component.{DOMAIN}.{item.label}")
            if isinstance(text, str) and text.strip():
                names[item.key] = text.strip()
    except Exception as err:  # noqa: BLE001 — the English name is good enough
        _LOGGER.debug("going-away notice: feature names not read: %s", err)
    return names


async def find_uses(
    hass: Any, entities: Optional[Dict[str, GoingAway]] = None,
) -> Dict[str, Tuple[GoingAway, List[str]]]:
    """``name -> (entry, places)`` for every sensor and action of the table
    this home uses. A sensor is named by its entity id; its ``places`` hold
    "automation", "script", "dashboard", "energy" and one "helper: <name>"
    per helper (plain "helper" for one without a name). An action is named
    ``solar_energy_management.<action>``; its places are "automation",
    "script" and "dashboard". Every source is walked once, with one pattern
    for all the names."""
    if entities is None:
        entities = going_away_entities(hass)
    actions = {action_name(item): item for item in of_kind(KIND_ACTION)}
    if not entities and not actions:
        return {}
    pattern = _word_pattern([*entities, *actions])
    in_text = {kind: entities_in_configs(hass, kind, pattern)
               for kind in (AUTOMATION, SCRIPT)}
    in_dashboards = await entities_in_dashboards(hass, pattern)
    in_energy = await entities_in_energy(hass, entities) if entities else set()
    in_entries = entities_in_other_entries(hass, pattern) if entities else {}
    uses: Dict[str, Tuple[GoingAway, List[str]]] = {}
    for name, item in sorted({**entities, **actions}.items()):
        sensor = item.kind == KIND_SENSOR
        places = [kind for kind in (AUTOMATION, SCRIPT)
                  if name in in_text[kind] or (sensor and _used_by(hass, kind, name))]
        if name in in_dashboards:
            places.append(DASHBOARD)
        if sensor and name in in_energy:
            places.append(ENERGY)
        if sensor:
            places += [f"{HELPER}: {title}" if title else HELPER
                       for title in in_entries.get(name, ())]
        if places:
            uses[name] = (item, places)
    return uses


def _soonest(items: Iterable[GoingAway]) -> str:
    """The first release one of ``items`` goes in."""
    return min((item.gone_in for item in items), key=_version_key)


async def async_check_going_away(
    hass: Any, active: Optional[Callable[[], bool]] = None,
) -> Dict[str, List[str]]:
    """Find the uses and keep the four Repairs in step with them, one per
    kind: each is filed while something of its kind is used, and deleted
    when nothing is. ``active``: asked before a Repair is touched; False
    (the entry was unloaded meanwhile) leaves them alone. Returns what is
    used and where: ``entity_id -> places``, ``solar_energy_management.
    <action> -> places``, for a feature that is on ``<option key> ->
    ["on"]`` and for a changed setting ``<option key> -> ["changed"]``.
    Never raises."""
    try:
        from .coordinator import repair_issues
        entities = going_away_entities(hass)
        uses = await find_uses(hass, entities)
        sensors = {name: (item, places) for name, (item, places) in uses.items()
                   if item.kind == KIND_SENSOR}
        actions = {name: (item, places) for name, (item, places) in uses.items()
                   if item.kind == KIND_ACTION}
        features = features_on(hass)
        names = await feature_names(hass, features) if features else {}
        settings = settings_changed(hass)
        touch = active is None or active()

        def _named(found: Dict[str, Tuple[GoingAway, List[str]]]) -> str:
            text = "; ".join(f"{n}: {', '.join(p)}" for n, (_i, p) in found.items())
            return f" ({text})" if text else ""

        def _keep(found: Any, raise_it: Callable[[], None],
                  clear_it: Callable[[Any], None]) -> str:
            if not touch:
                return "Repair left alone (SEM was unloaded)"
            if found:
                raise_it()
                return "Repair raised"
            clear_it(hass)
            return "Repair cleared"

        outcome = (
            _keep(sensors, lambda: repair_issues.raise_sensors_going_away(
                hass, version=_soonest(i for i, _p in sensors.values()),
                uses=[(n, p) for n, (_i, p) in sensors.items()]),
                repair_issues.clear_sensors_going_away),
            _keep(features, lambda: repair_issues.raise_features_going_away(
                hass, version=_soonest(features),
                names=[names.get(i.key) or i.name for i in features]),
                repair_issues.clear_features_going_away),
            _keep(actions, lambda: repair_issues.raise_actions_going_away(
                hass, version=_soonest(i for i, _p in actions.values()),
                uses=[(n, p) for n, (_i, p) in actions.items()]),
                repair_issues.clear_actions_going_away),
            _keep(settings, lambda: repair_issues.raise_settings_going_away(
                hass, version=_soonest(i for i, _v in settings),
                rows=[setting_line(i, v) for i, v in settings]),
                repair_issues.clear_settings_going_away),
        )
        on = ", ".join(item.key for item in features)
        _LOGGER.debug(
            "going-away notice: sensors %d of %d in use%s, %s; "
            "features %d of %d on%s, %s; actions %d of %d called%s, %s",
            len(sensors), len(entities), _named(sensors), outcome[0],
            len(features), len(of_kind(KIND_FEATURE)), f" ({on})" if on else "",
            outcome[1],
            len(actions), len(of_kind(KIND_ACTION)), _named(actions), outcome[2])
        held = ", ".join(f"{key}={value}" for key, value, _own in (
            setting_line(i, v) for i, v in settings))
        _LOGGER.debug(
            "going-away notice: settings %d of %d changed%s, %s",
            len(settings), len(of_kind(KIND_SETTING)),
            f" ({held})" if held else "", outcome[3])
        return {
            **{name: places for name, (_i, places) in sensors.items()},
            **{item.key: [SWITCHED_ON] for item in features},
            **{name: places for name, (_i, places) in actions.items()},
            **{item.key: [CHANGED] for item, _v in settings},
        }
    except Exception as err:  # noqa: BLE001 — a notice never stops SEM
        _LOGGER.debug("going-away notice: check failed: %s", err)
        return {}


def clear_all(hass: Any) -> None:
    """SEM is being removed: none of its notices has anything left to say."""
    try:
        from .coordinator import repair_issues
        repair_issues.clear_sensors_going_away(hass)
        repair_issues.clear_features_going_away(hass)
        repair_issues.clear_actions_going_away(hass)
        repair_issues.clear_settings_going_away(hass)
    except Exception as err:  # noqa: BLE001 — a removal always completes
        _LOGGER.debug("going-away notice: not cleared at removal: %s", err)


def _settings_held(hass: Any) -> Set[Tuple[str, Any]]:
    """(#1528) The changed settings and their values, to see a change by.
    One number under two types (``4``, ``4.0``) is one value. Never raises
    on a value: a failure here would stop every notice from being set up."""
    held: Set[Tuple[str, Any]] = set()
    for item, value in settings_changed(hass):
        number: Optional[float] = None
        if not isinstance(value, (str, bytes, bool)):   # "4" is not 4
            try:
                number = float(value)
            except (TypeError, ValueError, OverflowError):
                number = None
        # NaN is not equal to itself and would read as a change every time
        held.add((item.key, number if number is not None and number == number
                  else _shown(value)))
    return held


def schedule_check(hass: Any, entry: Any) -> None:
    """Run the first check ``START_DELAY_S`` after Home Assistant has started
    (a reload of the entry counts as started). After that, a change to what
    the check reads arms ONE check ``RECHECK_DELAY_S`` later; a change while
    one is armed adds nothing, and a change before the first check does
    nothing. On unload the armed check is cancelled and the Repairs
    deleted: the next start files them again if they are still true. Never
    per update cycle. Never raises.

    (#1529) A feature switched on or off: SEM's switches and selects store a
    flip in the config entry without a reload, so the entry's update
    listener arms the check, and only when the set of features that are on
    has changed, or a listed setting or its value (#1528; SEM stores many
    other values there). A change that reloads
    SEM (the options flow, a setting saved from the dashboard) ends here
    with the unload, and the new start runs the first check."""
    try:
        from homeassistant.core import callback
        from homeassistant.helpers import entity_registry as er
        from homeassistant.helpers.event import async_call_later
        from homeassistant.helpers.start import async_at_started


        state: Dict[str, Any] = {
            "first_ran": False, "timer": None, "stopped": False,
            "features": {item.key for item in features_on(hass)},
            "settings": _settings_held(hass)}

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

        async def _options_changed(_hass: Any, _entry: Any) -> None:
            now_on = {item.key for item in features_on(hass)}
            now_held = _settings_held(hass)
            if now_on != state["features"] or now_held != state["settings"]:
                state["features"] = now_on
                state["settings"] = now_held
                _changed()

        @callback
        def _stop() -> None:
            state["stopped"] = True
            if state["timer"] is not None:
                state["timer"]()
                state["timer"] = None
            # (review) The Repairs STAY at unload. A reload is an unload:
            # deleting one there also deleted the user's "Ignore", and the
            # Repair came back after every options save. The next start
            # check raises or clears it; a removed SEM clears it
            # (``clear_all``, called from ``async_remove_entry``).

        entry.async_on_unload(_stop)
        entry.async_on_unload(async_at_started(hass, _started))
        for event in RECHECK_EVENTS:
            entry.async_on_unload(hass.bus.async_listen(event, _changed))
        entry.async_on_unload(hass.bus.async_listen(
            er.EVENT_ENTITY_REGISTRY_UPDATED, _changed, event_filter=_ours_to_watch))
        entry.async_on_unload(entry.add_update_listener(_options_changed))
    except Exception as err:  # noqa: BLE001 — a notice never stops SEM
        _LOGGER.debug("going-away notice: not scheduled: %s", err)
