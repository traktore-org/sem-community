"""(#1522) A home is told one release ahead when a sensor it uses will go.

SEM will remove sensors that nothing in SEM reads. A user's own automation,
script, dashboard or helper may still read one, or the Energy dashboard. So
one Repair names each such sensor and where it is used.

The table is checked against the code (every key is a real entity key, and
none is named by a card, the SEM dashboard, a service or a user doc). The
finder runs against Home Assistant's own automation, script, Lovelace and
energy components, its config entries and its entity and issue registries.

The first 21 sensors are gone and the table names no sensor today
(tests/test_1522_sensors_removed.py). So the finder is tested with sensor
entries this file puts into the table itself.
"""
from __future__ import annotations

import ast
import json
import re
from pathlib import Path

import pytest
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.setup import async_setup_component

from custom_components.solar_energy_management import going_away
from custom_components.solar_energy_management.const import DOMAIN
from custom_components.solar_energy_management.going_away import (
    GOING_AWAY, GONE_IN, KIND_ACTION, KIND_FEATURE, KIND_SENSOR, GoingAway,
    async_check_going_away, of_kind,
)

_ROOT = Path(__file__).resolve().parents[1]
ISSUE = "sensors_going_away"
#: (#1529) the table also holds features and actions; these are its sensors
SENSORS = of_kind(KIND_SENSOR)
COST = "test_going_cost"           # a sensor this file puts into the table
FLAG = "test_going_flag"           # a second one
OTHER = "test_going_other"         # a third, used nowhere
#: every sensor key this file puts into the table: 13, three over the cap
INJECTED = (COST, FLAG, OTHER, *(f"test_going_{n:02d}" for n in range(10)))


@pytest.fixture(autouse=True)
def _a_table_with_sensors(monkeypatch):
    """The table as the finder sees it in every test here: the real one
    plus ``INJECTED``, none of them a key SEM has."""
    monkeypatch.setattr(going_away, "GOING_AWAY", (
        *(GoingAway("sensor", key, GONE_IN) for key in INJECTED), *GOING_AWAY))
#: docs/*.md that are our own notes, not for users
_INTERNAL_DOCS = frozenset({
    "BUG_CLASSES.md", "AUDIT_BACKLOG.md", "AUDIT_PLAYBOOK.md",
    "hardware_proof.md", "UI_PATTERNS.md", "COMPARISON.md",
})


# ── the table ────────────────────────────────────────────────────────────

def _description_keys(module: str, table: str) -> set:
    """The ``key=`` of every entity description in ``module``'s ``table``."""
    tree = ast.parse((_ROOT / module).read_text(encoding="utf-8"))
    keys = set()
    for node in ast.walk(tree):
        target = None
        if isinstance(node, ast.Assign):
            target = node.targets[0]
        elif isinstance(node, ast.AnnAssign):
            target = node.target
        if getattr(target, "id", None) != table:
            continue
        keys |= {kw.value.value for n in ast.walk(node.value)
                 if isinstance(n, ast.Call) for kw in n.keywords
                 if kw.arg == "key" and isinstance(kw.value, ast.Constant)}
    return keys


def test_every_table_key_is_a_real_entity_key():
    real = {"sensor": _description_keys("sensor.py", "SENSOR_TYPES"),
            "binary_sensor": _description_keys("binary_sensor.py", "BINARY_SENSOR_TYPES")}
    assert len(real["sensor"]) > 200 and len(real["binary_sensor"]) >= 10
    unknown = [i for i in SENSORS if i.key not in real.get(i.platform, ())]
    assert not unknown, f"not an entity key (a typo?): {unknown}"


def test_the_table_is_whole_and_names_one_release():
    # the first 21 are gone; no other sensor is announced yet
    assert len(SENSORS) == 0
    assert len({(i.platform, i.key) for i in GOING_AWAY}) == len(GOING_AWAY)
    # no binary sensor is announced; the table still takes the platform
    assert {i.platform for i in SENSORS} <= {"sensor"}
    # (#1529) everything listed has gone by now: the real table may be empty
    assert {i.gone_in for i in GOING_AWAY} <= {GONE_IN} == {"2.5.0"}


def _reader_files() -> dict:
    """Where SEM or its docs would name a sensor it still shows or reads."""
    files = {
        "card": sorted((_ROOT / "dashboard" / "card" / "src").rglob("*.js")),
        "template": [_ROOT / "dashboard" / "sem_next_template.yaml"],
        "service": [_ROOT / "services.yaml"],
        "user doc": [_ROOT / "README.md"] + sorted(
            p for p in (_ROOT / "docs").glob("*.md")
            if p.name not in _INTERNAL_DOCS),
    }
    return {kind: [(p, p.read_text(encoding="utf-8", errors="replace"))
                   for p in paths] for kind, paths in files.items()}


def _named(key: str, files: dict) -> list:
    word = re.compile(r"(?<![A-Za-z0-9_])" + re.escape(key) + r"(?![A-Za-z0-9_])")
    return [f"{kind}: {path.relative_to(_ROOT)}"
            for kind, texts in files.items() for path, text in texts
            if word.search(text)]


def test_no_table_key_is_named_by_a_card_the_template_a_service_or_a_user_doc():
    files = _reader_files()
    assert len(files["card"]) > 20 and len(files["user doc"]) > 10
    for texts in files.values():
        assert all(text for _p, text in texts)
    # the search finds what is there: a sensor a card reads, and one a
    # user doc lists
    assert any(n.startswith("card") for n in _named("battery_soc", files))
    assert any(n.startswith("user doc")
               for n in _named("battery_scheduler_reason", files))
    named = {i.key: hits for i in SENSORS if (hits := _named(i.key, files))}
    assert not named, f"still shown or documented, so it stays: {named}"


def test_no_python_reads_a_table_entity_by_its_id():
    """SEM's own code names none of them as an entity (``sem_<key>``), apart
    from the platform file that defines it."""
    skip = ("tests", "scripts", "graphify-out", "dashboard", "node_modules")
    texts = [(p, p.read_text(encoding="utf-8", errors="replace"))
             for p in sorted(_ROOT.rglob("*.py"))
             if p.relative_to(_ROOT).parts[0] not in skip]
    assert len(texts) > 100
    hits = {}
    for item in SENSORS:
        word = re.compile(r"(?<![A-Za-z0-9_])sem_" + re.escape(item.key)
                          + r"(?![A-Za-z0-9_])")
        found = [str(p.relative_to(_ROOT)) for p, text in texts
                 if p.name != f"{item.platform}.py" and word.search(text)]
        if found:
            hits[item.key] = found
    assert not hits, hits


# ── the finder and the Repair, against Home Assistant ────────────────────

def _entity(hass, key: str = COST, platform: str = "sensor", **kwargs) -> str:
    """A SEM entity in the entity registry, as the platform registers it."""
    return er.async_get(hass).async_get_or_create(
        platform, DOMAIN, f"sem_{key}", suggested_object_id=f"sem_{key}",
        **kwargs).entity_id


def _issue(hass):
    return ir.async_get(hass).async_get_issue(DOMAIN, ISSUE)


async def _automation(hass, entity_id: str) -> None:
    assert await async_setup_component(hass, "automation", {"automation": {
        "alias": "mine",
        "trigger": {"platform": "state", "entity_id": entity_id},
        "action": {"service": "homeassistant.update_entity",
                   "target": {"entity_id": "sensor.other"}}}})
    await hass.async_block_till_done()


async def _script(hass, entity_id: str) -> None:
    assert await async_setup_component(hass, "script", {"script": {"mine": {
        "sequence": [{"service": "homeassistant.update_entity",
                      "target": {"entity_id": entity_id}}]}}})
    await hass.async_block_till_done()


async def _dashboard(hass, url_path, config):
    """A storage dashboard in Home Assistant's own Lovelace, holding ``config``
    (None: registered, never saved, so its loader raises)."""
    from homeassistant.components.lovelace.dashboard import LovelaceStorage
    if "lovelace" not in hass.config.components:
        assert await async_setup_component(hass, "lovelace", {})
        await hass.async_block_till_done()
    dashboards = hass.data["lovelace"].dashboards
    if url_path not in dashboards:
        dashboards[url_path] = LovelaceStorage(
            hass, {"id": url_path.replace("-", "_"), "url_path": url_path})
    if config is not None:
        await dashboards[url_path].async_save(config)
    return dashboards[url_path]


def _card(entity_id: str) -> dict:
    return {"views": [{"path": "home", "cards": [
        {"type": "entities", "entities": ["sensor.other", entity_id]}]}]}


@pytest.mark.asyncio
async def test_a_sensor_used_in_an_automation_raises_the_repair_and_names_it(hass):
    entity_id = _entity(hass)
    _entity(hass, OTHER)                       # in the table, used nowhere
    await _automation(hass, entity_id)

    assert await async_check_going_away(hass) == {entity_id: ["automation"]}

    issue = _issue(hass)
    assert issue is not None
    assert issue.severity is ir.IssueSeverity.WARNING
    assert issue.is_fixable is False
    assert issue.translation_key == ISSUE
    assert issue.translation_placeholders == {
        "version": "2.5.0", "uses": f"- {entity_id} (automation)"}
    assert issue.learn_more_url.endswith(
        "docs/TROUBLESHOOTING.md#sem-tells-you-before-it-removes-something-you-use")


@pytest.mark.asyncio
async def test_a_sensor_used_in_a_script_raises_the_repair(hass):
    entity_id = _entity(hass, FLAG)
    assert entity_id == f"sensor.sem_{FLAG}"
    await _script(hass, entity_id)

    assert await async_check_going_away(hass) == {entity_id: ["script"]}
    assert _issue(hass).translation_placeholders["uses"] == f"- {entity_id} (script)"


@pytest.mark.asyncio
async def test_a_sensor_named_in_a_dashboard_raises_the_repair(hass):
    entity_id = _entity(hass)
    await _dashboard(hass, "my-home", _card(entity_id))

    assert await async_check_going_away(hass) == {entity_id: ["dashboard"]}
    assert _issue(hass).translation_placeholders["uses"] == f"- {entity_id} (dashboard)"


@pytest.mark.asyncio
async def test_every_place_is_named_once_in_one_line(hass):
    entity_id = _entity(hass)
    await _automation(hass, entity_id)
    await _script(hass, entity_id)
    await _dashboard(hass, "my-home", {"views": [{"cards": [
        {"type": "markdown",
         "content": "{{ states('" + entity_id + "') }} and " + entity_id}]}]})

    await async_check_going_away(hass)
    assert _issue(hass).translation_placeholders["uses"] == (
        f"- {entity_id} (automation, script, dashboard)")


@pytest.mark.asyncio
async def test_an_unused_sensor_raises_nothing(hass):
    entity_id = _entity(hass)
    await _automation(hass, "sensor.sem_battery_soc")           # not in the table
    await _script(hass, "sensor.other")
    # a longer id that only starts like ours is another entity
    await _dashboard(hass, "my-home", _card(entity_id + "_2"))

    assert await async_check_going_away(hass) == {}
    assert _issue(hass) is None


@pytest.mark.asyncio
async def test_a_disabled_sensor_raises_nothing(hass):
    entity_id = _entity(hass, disabled_by=er.RegistryEntryDisabler.INTEGRATION)
    await _automation(hass, entity_id)
    await _dashboard(hass, "my-home", _card(entity_id))

    assert await async_check_going_away(hass) == {}
    assert _issue(hass) is None


@pytest.mark.asyncio
async def test_a_renamed_sensor_is_still_found(hass):
    old = _entity(hass)
    er.async_get(hass).async_update_entity(old, new_entity_id="sensor.what_today_cost")
    await _automation(hass, "sensor.what_today_cost")

    assert await async_check_going_away(hass) == {
        "sensor.what_today_cost": ["automation"]}
    assert "sensor.what_today_cost" in _issue(hass).translation_placeholders["uses"]


@pytest.mark.asyncio
async def test_a_sensor_with_the_older_unique_id_form_is_found(hass):
    from custom_components.solar_energy_management.tests.ha_plugin import (
        MockConfigEntry,
    )
    entry = MockConfigEntry(domain=DOMAIN, data={})
    entry.add_to_hass(hass)
    entity_id = er.async_get(hass).async_get_or_create(
        "sensor", DOMAIN, f"{entry.entry_id}_{COST}", config_entry=entry,
        suggested_object_id=f"sem_{COST}").entity_id
    await _script(hass, entity_id)

    assert await async_check_going_away(hass) == {entity_id: ["script"]}


@pytest.mark.asyncio
async def test_the_repair_is_cleared_when_the_use_stops(hass):
    entity_id = _entity(hass)
    board = await _dashboard(hass, "my-home", _card(entity_id))
    await async_check_going_away(hass)
    assert _issue(hass) is not None

    await board.async_save(_card("sensor.sem_battery_soc"))

    assert await async_check_going_away(hass) == {}
    assert _issue(hass) is None


@pytest.mark.asyncio
async def test_the_sem_dashboard_does_not_count(hass):
    from custom_components.solar_energy_management.features.dashboard_generator import (
        NEXT_DASHBOARD_PATH,
    )
    entity_id = _entity(hass)
    await _dashboard(hass, NEXT_DASHBOARD_PATH, _card(entity_id))

    assert await async_check_going_away(hass) == {}
    assert _issue(hass) is None


@pytest.mark.asyncio
async def test_a_dashboard_that_fails_to_load_is_skipped(hass):
    """A dashboard that was never saved raises from its own loader, another
    one breaks in a way nobody planned: the readable one is still read."""
    entity_id = _entity(hass)
    empty = await _dashboard(hass, "never-saved", None)
    with pytest.raises(Exception):           # noqa: B017, PT011 — HA's own error
        await empty.async_load(False)

    class Broken:
        async def async_load(self, force):
            raise RuntimeError("the file is gone")

    hass.data["lovelace"].dashboards["broken"] = Broken()
    try:
        assert await async_check_going_away(hass) == {}
        assert _issue(hass) is None
        await _dashboard(hass, "zz-good", _card(entity_id))
        assert await async_check_going_away(hass) == {entity_id: ["dashboard"]}
    finally:
        hass.data["lovelace"].dashboards.pop("broken")


@pytest.mark.asyncio
async def test_a_home_without_automations_scripts_or_dashboards_is_fine(hass):
    """Nothing is loaded: every answer is "not used there"."""
    _entity(hass)
    assert "automation" not in hass.config.components
    assert await async_check_going_away(hass) == {}
    assert _issue(hass) is None


@pytest.mark.asyncio
async def test_the_check_never_raises():
    assert await async_check_going_away(object()) == {}
    going_away.schedule_check(object(), object())        # logs, does not raise


@pytest.mark.asyncio
async def test_a_long_list_is_cut_at_ten_and_the_rest_is_counted(hass):
    assert len(INJECTED) == 13
    ids = sorted(_entity(hass, key) for key in INJECTED)
    await _dashboard(hass, "my-home", {"views": [{"cards": [
        {"type": "entities", "entities": ids}]}]})

    assert len(await async_check_going_away(hass)) == 13

    issue = _issue(hass)
    assert issue.translation_key == "sensors_going_away_more"
    lines = issue.translation_placeholders["uses"].split("\n")
    assert lines == [f"- {e} (dashboard)" for e in ids[:10]]
    assert issue.translation_placeholders["more"] == "3"

    # back under the cap: the same Repair, the short text
    await _dashboard(hass, "my-home", _card(ids[0]))
    await async_check_going_away(hass)
    assert _issue(hass).translation_key == ISSUE
    assert "more" not in _issue(hass).translation_placeholders


# ── uses the reference lookup does not see ───────────────────────────────

def _template(entity_id: str) -> dict:
    """A step that names the sensor only inside a template."""
    return {"service": "persistent_notification.create",
            "data": {"message": "Today: {{ states('" + entity_id + "') }}"}}


@pytest.mark.asyncio
async def test_a_template_in_an_automation_action_is_found(hass):
    from homeassistant.components.automation import automations_with_entity
    entity_id = _entity(hass)
    assert await async_setup_component(hass, "automation", {"automation": {
        "alias": "tell me", "trigger": {"platform": "event", "event_type": "x"},
        "action": _template(entity_id)}})
    await hass.async_block_till_done()
    assert automations_with_entity(hass, entity_id) == []   # HA's lookup misses it

    assert await async_check_going_away(hass) == {entity_id: ["automation"]}
    assert _issue(hass).translation_placeholders["uses"] == f"- {entity_id} (automation)"


@pytest.mark.asyncio
async def test_a_template_in_a_script_is_found(hass):
    from homeassistant.components.script import scripts_with_entity
    entity_id = _entity(hass)
    assert await async_setup_component(hass, "script", {"script": {"tell_me": {
        "variables": {"cost": "{{ states." + entity_id + ".state }}"},
        "sequence": [{"service": "persistent_notification.create",
                      "data": {"message": "{{ cost }}"}}]}}})
    await hass.async_block_till_done()
    assert scripts_with_entity(hass, entity_id) == []

    assert await async_check_going_away(hass) == {entity_id: ["script"]}


@pytest.mark.asyncio
async def test_both_ways_finding_one_automation_give_one_line(hass):
    from homeassistant.components.automation import automations_with_entity
    entity_id = _entity(hass)
    assert await async_setup_component(hass, "automation", {"automation": {
        "alias": "both", "trigger": {"platform": "state", "entity_id": entity_id},
        "action": _template(entity_id)}})
    await hass.async_block_till_done()
    assert automations_with_entity(hass, entity_id)          # the lookup finds it
    assert going_away.entities_in_configs(                   # and so does the text
        hass, "automation", going_away._word_pattern([entity_id])) == {entity_id}

    assert await async_check_going_away(hass) == {entity_id: ["automation"]}
    assert _issue(hass).translation_placeholders["uses"] == f"- {entity_id} (automation)"


@pytest.mark.asyncio
async def test_a_sensor_in_the_energy_dashboard_is_found(hass, hass_storage):
    from homeassistant.components.energy.data import async_get_manager
    entity_id = _entity(hass)
    other = _entity(hass, OTHER)
    hass.config.components.add("energy")
    manager = await async_get_manager(hass)
    await manager.async_update({"device_consumption": [
        {"stat_consumption": "sensor.fridge_energy"},
        {"stat_consumption": entity_id},
        {"stat_consumption": other + "_2", "name": "see " + other}]})

    # a value that IS the entity id; a longer id or a name that holds it is not
    assert await async_check_going_away(hass) == {entity_id: ["energy"]}
    assert _issue(hass).translation_placeholders["uses"] == f"- {entity_id} (energy)"


@pytest.mark.asyncio
async def test_a_helper_that_reads_the_sensor_is_found_and_named(hass):
    from custom_components.solar_energy_management.tests.ha_plugin import (
        MockConfigEntry,
    )
    entity_id = _entity(hass)
    MockConfigEntry(domain="utility_meter", title="Cost per week",
                    options={"source": entity_id, "cycle": "weekly"}).add_to_hass(hass)
    MockConfigEntry(domain="template", title="", data={}, options={"sensor": {
        "state": "{{ states('" + entity_id + "') | float(0) * 2 }}"}}).add_to_hass(hass)
    MockConfigEntry(domain="derivative", title="Other",
                    options={"source": entity_id + "_2"}).add_to_hass(hass)

    assert await async_check_going_away(hass) == {
        entity_id: ["helper: Cost per week", "helper"]}
    assert _issue(hass).translation_placeholders["uses"] == (
        f"- {entity_id} (helper: Cost per week, helper)")


@pytest.mark.asyncio
async def test_sems_own_config_entry_is_not_searched(hass):
    from custom_components.solar_energy_management.tests.ha_plugin import (
        MockConfigEntry,
    )
    entity_id = _entity(hass)
    MockConfigEntry(domain=DOMAIN, title="SEM", data={"a_sensor": entity_id},
                    options={"another": [entity_id]}).add_to_hass(hass)

    assert await async_check_going_away(hass) == {}
    assert _issue(hass) is None


@pytest.mark.asyncio
async def test_every_check_says_what_it_found(hass, caplog):
    import logging
    entity_id = _entity(hass)
    _entity(hass, OTHER)
    board = await _dashboard(hass, "my-home", _card(entity_id))
    with caplog.at_level(logging.DEBUG, logger=going_away.__name__):
        await async_check_going_away(hass)
        await board.async_save(_card("sensor.other"))
        await async_check_going_away(hass)
    lines = [r.getMessage() for r in caplog.records if r.name == going_away.__name__
             and "going-away notice: sensors" in r.getMessage()]
    rest = (f"; features 0 of {len(of_kind(KIND_FEATURE))} on, Repair cleared; "
            f"actions 0 of {len(of_kind(KIND_ACTION))} called, Repair cleared")
    assert lines == [
        f"going-away notice: sensors 1 of 2 in use ({entity_id}: dashboard), "
        "Repair raised" + rest,
        "going-away notice: sensors 0 of 2 in use, Repair cleared" + rest]


# ── when it runs ─────────────────────────────────────────────────────────

class _Entry:
    """Stands in for the config entry: it only collects what to undo. With
    ``real`` (a config entry in Home Assistant), an update of that entry
    reaches the listener the way Home Assistant calls it."""

    def __init__(self, real=None):
        self.undo, self.real = [], real

    def async_on_unload(self, func):
        self.undo.append(func)

    def add_update_listener(self, listener):
        if self.real is not None:
            return self.real.add_update_listener(listener)
        return lambda: None


class _Scheduled:
    """The check scheduled as setup does it, on a running Home Assistant (as
    on a reload), with every run counted."""

    def __init__(self, hass, monkeypatch, entry=None):
        self.hass, self.entry, self.checks = hass, _Entry(entry), 0
        real = going_away.async_check_going_away

        async def counted(*args, **kwargs):
            self.checks += 1
            return await real(*args, **kwargs)

        monkeypatch.setattr(going_away, "async_check_going_away", counted)
        going_away.schedule_check(hass, self.entry)

    async def after(self, seconds: float) -> None:
        from datetime import timedelta

        from homeassistant.util import dt as dt_util

        from custom_components.solar_energy_management.tests.ha_plugin import (
            async_fire_time_changed,
        )
        await self.hass.async_block_till_done()
        async_fire_time_changed(
            self.hass, dt_util.utcnow() + timedelta(seconds=seconds))
        await self.hass.async_block_till_done()

    async def first_check(self) -> None:
        await self.after(going_away.START_DELAY_S + 1)
        assert self.checks == 1

    def registry_event(self, entity_id: str, action: str = "update") -> None:
        data = {"action": action, "entity_id": entity_id}
        if action == "update":
            data["changes"] = {"name": None}
        self.hass.bus.async_fire(er.EVENT_ENTITY_REGISTRY_UPDATED, data)

    def unload(self) -> None:
        undo, self.entry.undo = self.entry.undo, []
        for func in undo:
            func()


@pytest.mark.asyncio
async def test_it_runs_once_after_start_and_again_when_a_dashboard_changes(
        hass, monkeypatch):
    entity_id = _entity(hass)
    board = await _dashboard(hass, "my-home", _card(entity_id))
    run = _Scheduled(hass, monkeypatch)             # HA is running: as on a reload
    try:
        await hass.async_block_till_done()
        assert run.checks == 0 and _issue(hass) is None      # not inside setup
        await run.first_check()
        assert _issue(hass) is not None

        await board.async_save(_card("sensor.other"))        # fires lovelace_updated
        await hass.async_block_till_done()
        assert run.checks == 1                                # armed, not run yet
        await run.after(going_away.RECHECK_DELAY_S + 1)
        assert run.checks == 2 and _issue(hass) is None
    finally:
        run.unload()


@pytest.mark.asyncio
async def test_a_change_before_the_first_check_does_nothing(hass, monkeypatch):
    entity_id = _entity(hass)
    await _automation(hass, entity_id)
    run = _Scheduled(hass, monkeypatch)
    try:
        for event in going_away.RECHECK_EVENTS:
            hass.bus.async_fire(event, {})
        run.registry_event("automation.mine")
        await run.after(going_away.RECHECK_DELAY_S + 1)
        assert run.checks == 0 and _issue(hass) is None

        await run.first_check()
        assert _issue(hass) is not None
        await run.after(going_away.RECHECK_DELAY_S + 1)     # nothing was left armed
        assert run.checks == 1
    finally:
        run.unload()


@pytest.mark.asyncio
async def test_a_change_while_home_assistant_starts_does_nothing(hass, monkeypatch):
    """During a start no check is armed yet, and the registry is busy."""
    from homeassistant.const import EVENT_HOMEASSISTANT_STARTED
    from homeassistant.core import CoreState
    entity_id = _entity(hass)
    await _automation(hass, entity_id)
    hass.set_state(CoreState.starting)
    run = _Scheduled(hass, monkeypatch)
    try:
        for n in range(5):
            run.registry_event(f"automation.loaded_{n}", "create")
        hass.bus.async_fire("automation_reloaded", {})
        await run.after(going_away.RECHECK_DELAY_S + 1)
        assert run.checks == 0 and _issue(hass) is None

        hass.set_state(CoreState.running)
        hass.bus.async_fire(EVENT_HOMEASSISTANT_STARTED)
        await run.after(going_away.RECHECK_DELAY_S + 1)     # still too early
        assert run.checks == 0
        await run.first_check()
        assert _issue(hass) is not None
    finally:
        run.unload()


@pytest.mark.asyncio
async def test_deleting_the_automation_clears_the_repair_without_a_reload_event(
        hass, monkeypatch):
    """Home Assistant's settings page deletes an automation by removing its
    entity registry entry. It fires no ``automation_reloaded``."""
    entity_id = _entity(hass)
    assert await async_setup_component(hass, "automation", {"automation": {
        "id": "made_in_the_ui", "alias": "mine",
        "trigger": {"platform": "event", "event_type": "x"},
        "action": _template(entity_id)}})
    await hass.async_block_till_done()
    registry = er.async_get(hass)
    automation_id = registry.async_get_entity_id("automation", "automation", "made_in_the_ui")
    assert automation_id
    reloads = []
    stop = hass.bus.async_listen("automation_reloaded", reloads.append)
    run = _Scheduled(hass, monkeypatch)
    try:
        await run.first_check()
        assert _issue(hass) is not None

        registry.async_remove(automation_id)
        await run.after(going_away.RECHECK_DELAY_S + 1)
        assert not reloads
        assert run.checks == 2 and _issue(hass) is None
    finally:
        stop()
        run.unload()


@pytest.mark.asyncio
async def test_a_burst_of_registry_events_gives_one_check(hass, monkeypatch):
    _entity(hass)
    run = _Scheduled(hass, monkeypatch)
    try:
        await run.first_check()
        for n in range(10):
            run.registry_event(f"automation.made_{n}", "create")
            run.registry_event(f"script.changed_{n}")
        for event in going_away.RECHECK_EVENTS:
            hass.bus.async_fire(event, {})
        await run.after(going_away.RECHECK_DELAY_S + 1)
        assert run.checks == 2

        await run.after(going_away.RECHECK_DELAY_S + 1)     # and no second one
        assert run.checks == 2
    finally:
        run.unload()


@pytest.mark.asyncio
async def test_a_registry_event_for_another_domain_arms_nothing(hass, monkeypatch):
    entity_id = _entity(hass)
    registry = er.async_get(hass)
    light = registry.async_get_or_create("light", "demo", "kitchen").entity_id
    await _automation(hass, entity_id)
    run = _Scheduled(hass, monkeypatch)
    try:
        await run.first_check()
        assert _issue(hass) is not None

        registry.async_update_entity(light, name="Kitchen")          # a real event
        registry.async_remove(light)
        run.registry_event("sensor.automation_of_someone_else")
        await run.after(going_away.RECHECK_DELAY_S + 1)
        assert run.checks == 1

        # one of SEM's own entities: the user turns the sensor off
        registry.async_update_entity(
            entity_id, disabled_by=er.RegistryEntryDisabler.USER)
        await run.after(going_away.RECHECK_DELAY_S + 1)
        assert run.checks == 2 and _issue(hass) is None
    finally:
        run.unload()


@pytest.mark.asyncio
async def test_unload_cancels_an_armed_check_and_keeps_the_repair(hass, monkeypatch):
    entity_id = _entity(hass)
    await _automation(hass, entity_id)
    run = _Scheduled(hass, monkeypatch)
    try:
        await run.first_check()
        assert _issue(hass) is not None

        hass.bus.async_fire("automation_reloaded", {})       # arms a check
        await hass.async_block_till_done()
        run.unload()
        # (review) kept at unload: a reload must not drop the user's "Ignore"
        assert _issue(hass) is not None
        await run.after(going_away.RECHECK_DELAY_S + 1)
        assert run.checks == 1 and _issue(hass) is not None   # the armed check never ran
        going_away.clear_all(hass)                             # a removed SEM clears it
        assert _issue(hass) is None

        hass.bus.async_fire("automation_reloaded", {})       # nobody listens now
        await run.after(going_away.RECHECK_DELAY_S + 1)
        assert run.checks == 1
    finally:
        run.unload()


@pytest.mark.asyncio
async def test_unload_before_the_first_check_cancels_it(hass, monkeypatch):
    entity_id = _entity(hass)
    await _automation(hass, entity_id)
    run = _Scheduled(hass, monkeypatch)
    await hass.async_block_till_done()
    run.unload()
    await run.after(going_away.START_DELAY_S + 1)
    assert run.checks == 0 and _issue(hass) is None


@pytest.mark.asyncio
async def test_a_check_that_ends_after_unload_leaves_the_repair_alone(hass):
    entity_id = _entity(hass)
    await _automation(hass, entity_id)
    assert await async_check_going_away(hass, active=lambda: False) == {
        entity_id: ["automation"]}
    assert _issue(hass) is None


def test_setup_schedules_the_check_and_nothing_else_calls_it():
    from .ast_contracts import call_sites
    sites = {Path(str(p)).name for p, _l, _k in call_sites("schedule_check")}
    assert sites == {"__init__.py"}, sites
    # never per update cycle: only going_away.py itself calls the check
    callers = {Path(str(p)).name for p, _l, _k in call_sites("async_check_going_away")}
    assert callers <= {"going_away.py"}, callers


# ── the words ────────────────────────────────────────────────────────────

def _texts() -> dict:
    files = [_ROOT / "strings.json", *sorted((_ROOT / "translations").glob("*.json"))]
    assert len(files) == 17
    return {f.name: json.loads(f.read_text(encoding="utf-8"))["issues"] for f in files}


def test_the_repair_has_its_words_in_every_language():
    texts = _texts()
    english = texts["strings.json"]
    for name, issues in texts.items():
        short, long = issues[ISSUE], issues["sensors_going_away_more"]
        assert short["title"] and short["title"] == long["title"], name
        for text in (short["description"], long["description"]):
            assert "{version}" in text and "\n\n{uses}\n\n" in text, name
            # the last sentence says where to ask for the sensor to stay
            assert "GitHub" in text.split("\n\n")[-1], name
            assert set(re.findall(r"\{(\w+)\}", text)) <= {"version", "uses", "more"}, name
        assert "{more}" in long["description"], name
        assert "{more}" not in short["description"], name
        if name not in ("strings.json", "en.json"):
            assert short["description"] != english[ISSUE]["description"], name
            assert short["title"] != english[ISSUE]["title"], name
    assert texts["en.json"][ISSUE] == english[ISSUE]


def test_the_english_text_uses_plain_words():
    english = _texts()["strings.json"]
    for key in (ISSUE, "sensors_going_away_more"):
        text = english[key]["title"] + " " + english[key]["description"]
        assert "will be removed in SEM {version}" in text
        assert ("an automation, a script, a dashboard, a helper or the Energy "
                "dashboard") in text
        assert text.endswith("If you still need this sensor, tell us in an issue "
                             "on GitHub before then.")
        assert "deprecat" not in text.lower()
