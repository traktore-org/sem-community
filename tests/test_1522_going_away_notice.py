"""(#1522) A home is told one release ahead when a sensor it uses will go.

SEM will remove sensors that nothing in SEM reads. A user's own automation,
script or dashboard may still read one. So one Repair names each such sensor
and where it is used. Nothing is removed by this change.

The table is checked against the code (every key is a real entity key, and
none is named by a card, the SEM dashboard, a service or a user doc). The
finder runs against Home Assistant's own automation, script and Lovelace
components, and its own entity and issue registries.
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
    GOING_AWAY, GONE_IN, async_check_going_away,
)

_ROOT = Path(__file__).resolve().parents[1]
ISSUE = "sensors_going_away"
COST = "daily_net_cost"            # a sensor in the table
FLAG = "battery_session_type"      # a second sensor in the table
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
    unknown = [i for i in GOING_AWAY if i.key not in real.get(i.platform, ())]
    assert not unknown, f"not an entity key (a typo?): {unknown}"


def test_the_table_is_whole_and_names_one_release():
    assert len(GOING_AWAY) == 24
    assert len({(i.platform, i.key) for i in GOING_AWAY}) == len(GOING_AWAY)
    # no binary sensor is announced; the table still takes the platform
    assert {i.platform for i in GOING_AWAY} == {"sensor"}
    assert {i.gone_in for i in GOING_AWAY} == {GONE_IN} == {"2.5.0"}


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
    named = {i.key: hits for i in GOING_AWAY if (hits := _named(i.key, files))}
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
    for item in GOING_AWAY:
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
    _entity(hass, "monthly_net_cost")          # in the table, used nowhere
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
        "docs/TROUBLESHOOTING.md#a-sensor-you-use-will-be-removed")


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
        "sensor", DOMAIN, f"{entry.entry_id}_daily_net_cost", config_entry=entry,
        suggested_object_id="sem_daily_net_cost").entity_id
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
    keys = [i.key for i in GOING_AWAY if i.platform == "sensor"][:13]
    ids = sorted(_entity(hass, key) for key in keys)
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


# ── when it runs ─────────────────────────────────────────────────────────

class _Entry:
    """Stands in for the config entry: it only collects what to undo."""

    def __init__(self):
        self.undo = []

    def async_on_unload(self, func):
        self.undo.append(func)


@pytest.mark.asyncio
async def test_it_runs_once_after_start_and_again_when_a_dashboard_changes(hass):
    from datetime import timedelta

    from homeassistant.util import dt as dt_util

    from custom_components.solar_energy_management.tests.ha_plugin import (
        async_fire_time_changed,
    )
    entity_id = _entity(hass)
    board = await _dashboard(hass, "my-home", _card(entity_id))
    entry = _Entry()
    try:
        going_away.schedule_check(hass, entry)     # HA is running: as on a reload
        await hass.async_block_till_done()
        assert _issue(hass) is None                # not inside setup
        async_fire_time_changed(
            hass, dt_util.utcnow() + timedelta(seconds=going_away.START_DELAY_S + 1))
        await hass.async_block_till_done()
        assert _issue(hass) is not None

        await board.async_save(_card("sensor.other"))     # fires lovelace_updated
        await hass.async_block_till_done()
        assert _issue(hass) is None
    finally:
        for undo in entry.undo:
            undo()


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
        assert "{more}" in long["description"], name
        assert "{more}" not in short["description"], name
        if name not in ("strings.json", "en.json"):
            assert short["description"] != english[ISSUE]["description"], name
            assert short["title"] != english[ISSUE]["title"], name


def test_the_english_text_uses_plain_words():
    english = _texts()["strings.json"]
    for key in (ISSUE, "sensors_going_away_more"):
        text = english[key]["title"] + " " + english[key]["description"]
        assert "will be removed in SEM {version}" in text
        assert "deprecat" not in text.lower()
