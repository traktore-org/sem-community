"""(#1529) A home is told one release ahead when a feature or an action it
uses will go.

Two more kinds of thing join the sensors of #1522 in the one table: a
feature that is off by default (told when this home has switched it on) and
an action nothing in SEM calls (told when an automation, a script or a
dashboard of this home names it). Each kind has its own Repair.

The notice is tested with a table of its own: four features and four
actions that exist only here (the ``_own_table`` fixture), each feature
with a name borrowed from a text SEM keeps. So the tests hold whatever the
real table lists. What the real table does list is checked against the
code: every feature key is a real option that is off by default and carries
the name SEM shows for it; every action is registered, described in
``services.yaml`` and called by no card, no screen of the SEM dashboard, no
other code and no user doc.
"""
from __future__ import annotations

import json
import logging
import re
from pathlib import Path

import pytest
import yaml
from homeassistant.helpers import issue_registry as ir
from homeassistant.setup import async_setup_component

from custom_components.solar_energy_management import going_away
from custom_components.solar_energy_management.const import DOMAIN
from custom_components.solar_energy_management.going_away import (
    GOING_AWAY, GONE_IN, KIND_ACTION, KIND_FEATURE, KIND_SENSOR, KIND_SETTING,
    GoingAway, async_check_going_away, of_kind,
)
from custom_components.solar_energy_management.tests.ha_plugin import (
    MockConfigEntry,
)

from .test_1522_going_away_notice import (
    INJECTED, _INTERNAL_DOCS, _Scheduled, _dashboard, _description_keys, _entity,
    _texts,
)

_ROOT = Path(__file__).resolve().parents[1]
SENSORS, FEATURES, ACTIONS = "sensors_going_away", "features_going_away", "actions_going_away"
#: the real table, as the code ships it
REAL = GOING_AWAY
#: the table these tests run on: a switch, a settings row of the SEM
#: dashboard, a field of the options flow and a select. The keys exist only
#: here; each name is a text SEM keeps.
SWITCH, ROW, FIELD, SELECT = "old_switch", "old_row", "old_field", "old_select"
OWN_FEATURES = (
    GoingAway("switch", SWITCH, GONE_IN, KIND_FEATURE, name="Export guard",
              label="entity.switch.export_guard_enabled.name"),
    GoingAway("option", ROW, GONE_IN, KIND_FEATURE, name="load management",
              label="dashboard.next_more_load_mgmt"),
    GoingAway("option", FIELD, GONE_IN, KIND_FEATURE,
              name="Minimum solar power to start EV charging (W)",
              label="options.step.settings_ev.data.minimum_solar_power"),
    GoingAway("select", SELECT, GONE_IN, KIND_FEATURE, name="Pause Charging For",
              label="entity.select.pause_duration.name", on=("weekly", "all")),
)
#: option key -> (a stored value that switches it on, the name SEM shows)
ON = {SWITCH: (True, "Export guard"), ROW: (True, "load management"),
      FIELD: (True, "Minimum solar power to start EV charging (W)"),
      SELECT: ("weekly", "Pause Charging For")}
LISTED = ("old_action", "old_action_two", "old_sync", "old_backfill")


def _real(kind: str):
    return tuple(item for item in REAL if item.kind == kind)


@pytest.fixture(autouse=True)
def _own_table(monkeypatch):
    """The real sensors, and features and actions of our own."""
    monkeypatch.setattr(going_away, "GOING_AWAY", (
        # (#1522) the real sensors have gone; the sensor file's own stand in
        *(GoingAway("sensor", key, GONE_IN) for key in INJECTED),
        *_real(KIND_SENSOR), *OWN_FEATURES,
        *(GoingAway("action", key, GONE_IN, KIND_ACTION) for key in LISTED)))


def _read(path: str) -> str:
    return (_ROOT / path).read_text(encoding="utf-8")


def _issue(hass, issue_id: str):
    return ir.async_get(hass).async_get_issue(DOMAIN, issue_id)


def _sem(hass, **options) -> MockConfigEntry:
    """SEM's config entry, as a default install has it, plus ``options``."""
    entry = MockConfigEntry(domain=DOMAIN, title="SEM", options=options,
                            data={"observer_mode": True, "daily_ev_target": 10})
    entry.add_to_hass(hass)
    return entry


# ── the table ────────────────────────────────────────────────────────────

def test_the_real_table_holds_one_release_and_no_key_twice():
    # every listed thing has gone by now, so the real table may be empty
    assert {i.gone_in for i in REAL} <= {GONE_IN} == {"2.5.0"}
    # (#1528) a fourth kind: settings no screen shows (their own test file)
    assert {i.kind for i in REAL} <= {
        KIND_SENSOR, KIND_FEATURE, KIND_ACTION, KIND_SETTING}
    assert len({(i.platform, i.key) for i in REAL}) == len(REAL)
    assert {i.platform for i in _real(KIND_ACTION)} <= {"action"}
    assert {i.platform for i in _real(KIND_FEATURE)} <= {"switch", "option", "select"}


def test_the_table_of_these_tests_is_the_one_the_notice_reads():
    assert [i.key for i in of_kind(KIND_FEATURE)] == list(ON)
    assert tuple(i.key for i in of_kind(KIND_ACTION)) == LISTED
    assert tuple(i.key for i in of_kind(KIND_SENSOR)) == (
        *INJECTED, *(i.key for i in _real(KIND_SENSOR)))


def test_every_real_feature_is_an_option_that_is_off_by_default():
    from custom_components.solar_energy_management.persisted_flags import (
        PERSISTED_FLAG_DEFAULTS,
    )
    coordinator = _read("coordinator/coordinator.py")
    for item in _real(KIND_FEATURE):
        key = item.key
        if item.platform == "switch":
            # a switch; silence means off, at setup and every cycle
            assert item.on == ()
            assert key in _description_keys("switch.py", "SWITCH_TYPES")
            assert PERSISTED_FLAG_DEFAULTS[key] is False
            assert f'bool(self.config.get("{key}", False))' in coordinator
        elif item.platform == "select":
            assert key in _description_keys("select.py", "SELECT_TYPES")
            assert item.on and "off" not in item.on
        else:
            # a field of the options flow or a row the SEM dashboard writes
            assert item.on == ()
            assert (f'_c("{key}", False)' in _read("config_flow.py")
                    or f"optSwitch(o, '{key}', false)" in _read(
                        "dashboard/card/src/util/next-settings.js")), key
            assert f'bool(self.config.get("{key}", False))' in coordinator
        # and no install default switches it on
        for path in ("consts/core.py", "const.py"):
            assert f'"{key}": True' not in _read(path), (path, key)


@pytest.mark.parametrize("features", [_real(KIND_FEATURE), OWN_FEATURES])
def test_every_feature_carries_the_name_sem_shows_today(features):
    strings = json.loads(_read("strings.json"))
    dashboard = json.loads(_read("dashboard/translations.json"))["en"]
    for item in features:
        source, _, rest = item.label.partition(".")
        if source == "dashboard":
            shown = dashboard[rest]
        else:
            shown = strings
            for part in item.label.split("."):
                shown = shown[part]
        assert shown == item.name, item.key
        assert source in ("entity", "options", "dashboard"), item.label


def test_every_real_action_is_registered_and_described():
    setup = _read("__init__.py")
    described = yaml.safe_load(_read("services.yaml"))
    for item in _real(KIND_ACTION):
        assert re.search(
            r'async_register\(\s*DOMAIN,\s*"' + item.key + r'",', setup), item.key
        assert isinstance(described.get(item.key), dict), item.key
        assert described[item.key].get("description"), item.key
        assert going_away.action_name(item) == f"solar_energy_management.{item.key}"
    # one that stays is not in the table
    assert "export_session_history" in described
    assert "export_session_history" not in {i.key for i in _real(KIND_ACTION)}


def _word(name: str):
    return re.compile(r"(?<![A-Za-z0-9_])" + re.escape(name) + r"(?![A-Za-z0-9_])")


def test_no_card_the_template_or_a_user_doc_names_a_real_listed_action():
    cards = {p: p.read_text(encoding="utf-8")
             for p in sorted((_ROOT / "dashboard" / "card" / "src").rglob("*.js"))}
    docs = {p: p.read_text(encoding="utf-8", errors="replace")
            for p in [_ROOT / "README.md", *sorted(
                p for p in (_ROOT / "docs").glob("*.md")
                if p.name not in _INTERNAL_DOCS)]}
    template = _read("dashboard/sem_next_template.yaml")
    assert len(cards) > 20 and len(docs) > 10 and template
    # the search finds what is there: an action a card calls, one a doc names
    assert any(_word("set_option").search(t) for t in cards.values())
    assert any(_word("generate_dashboard").search(t) for t in docs.values())

    # The cards hold ONE list of actions they refuse while SEM only watches.
    # It calls nothing; it is set aside here.
    refused = re.compile(r"const WATCH_BLOCKED_SERVICES = new Set\(\[[^\]]*\]\);")
    base = _ROOT / "dashboard" / "card" / "src" / "base" / "sem-next-base.js"
    assert len(refused.findall(cards[base])) == 1
    cards[base] = refused.sub("", cards[base])

    for item in _real(KIND_ACTION):
        word = _word(item.key)
        named = [str(p.relative_to(_ROOT)) for p, text in {**cards, **docs}.items()
                 if word.search(text)]
        assert not named, f"{item.key} is still called or documented: {named}"
        assert not word.search(template), item.key


def test_no_other_python_calls_a_real_listed_action():
    """Each name is a text in ``__init__.py`` only (registered, removed at
    unload), and nothing there calls it."""
    skip = ("tests", "scripts", "graphify-out", "dashboard", "node_modules", "tools")
    texts = {p: p.read_text(encoding="utf-8", errors="replace")
             for p in sorted(_ROOT.rglob("*.py"))
             if p.relative_to(_ROOT).parts[0] not in skip}
    assert len(texts) > 100
    setup = texts[_ROOT / "__init__.py"]
    assert re.search(r'async_call\(\s*"number",\s*"set_value"', setup)   # it finds a call
    for item in _real(KIND_ACTION):
        quoted = re.compile("[\"']" + re.escape(item.key) + "[\"']")
        elsewhere = [str(p.relative_to(_ROOT)) for p, text in texts.items()
                     if p.name not in ("__init__.py", "going_away.py")
                     and quoted.search(text)]
        assert not elsewhere, f"{item.key}: {elsewhere}"
        assert not re.search(
            r"async_call\([^)]*[\"']" + re.escape(item.key) + "[\"']", setup), item.key
        assert not any(_word(f"{DOMAIN}.{item.key}").search(text)
                       for p, text in texts.items() if p.name != "going_away.py")


# ── features, against Home Assistant ─────────────────────────────────────

@pytest.mark.asyncio
async def test_a_default_install_raises_nothing(hass):
    _sem(hass)
    assert going_away.features_on(hass) == []
    assert await async_check_going_away(hass) == {}
    assert all(_issue(hass, key) is None for key in (SENSORS, FEATURES, ACTIONS))


@pytest.mark.asyncio
@pytest.mark.parametrize("key", list(ON))
async def test_a_feature_switched_on_raises_the_repair_by_its_name(hass, key):
    value, name = ON[key]
    _sem(hass, **{key: value})

    assert await async_check_going_away(hass) == {key: ["on"]}

    issue = _issue(hass, FEATURES)
    assert issue is not None
    assert issue.severity is ir.IssueSeverity.WARNING
    assert issue.is_fixable is False and issue.is_persistent is False
    assert issue.translation_key == FEATURES
    assert issue.translation_placeholders == {"version": "2.5.0", "uses": f"- {name}"}
    assert key not in issue.translation_placeholders["uses"]       # no code name
    assert issue.learn_more_url.endswith(
        "docs/TROUBLESHOOTING.md#sem-tells-you-before-it-removes-something-you-use")
    assert _issue(hass, SENSORS) is None and _issue(hass, ACTIONS) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("options", [
    {SWITCH: False}, {ROW: False}, {FIELD: False},
    {SELECT: "off"}, {SELECT: "something else"}, {SELECT: None},
    # a setting OF a feature that is off is not the feature
    {"old_row_dry_run": True, "old_row_reserve": 30},
    # features that stay: not in the table
    {"export_guard_enabled": True, "simulation_tab": True,
     "battery_peak_hold_enabled": True},
])
async def test_a_feature_that_is_off_raises_nothing(hass, options):
    _sem(hass, **options)
    assert await async_check_going_away(hass) == {}
    assert _issue(hass, FEATURES) is None


@pytest.mark.asyncio
async def test_the_options_decide_over_the_install_choice(hass):
    """As SEM reads its config: options over data."""
    MockConfigEntry(domain=DOMAIN, data={SELECT: "all", SWITCH: False},
                    options={SELECT: "off", SWITCH: True}).add_to_hass(hass)
    assert await async_check_going_away(hass) == {SWITCH: ["on"]}


@pytest.mark.asyncio
async def test_every_hint_option_that_sends_something_counts(hass):
    entry = _sem(hass, **{SELECT: "all"})
    assert await async_check_going_away(hass) == {SELECT: ["on"]}
    hass.config_entries.async_update_entry(entry, options={SELECT: "weekly"})
    assert await async_check_going_away(hass) == {SELECT: ["on"]}


@pytest.mark.asyncio
async def test_switching_the_feature_off_clears_the_repair(hass):
    entry = _sem(hass, **{SWITCH: True})
    await async_check_going_away(hass)
    assert _issue(hass, FEATURES) is not None

    hass.config_entries.async_update_entry(entry, options={SWITCH: False})

    assert await async_check_going_away(hass) == {}
    assert _issue(hass, FEATURES) is None


@pytest.mark.asyncio
async def test_several_features_are_listed_in_table_order(hass):
    _sem(hass, **{SELECT: "all", ROW: True})
    await async_check_going_away(hass)
    assert _issue(hass, FEATURES).translation_placeholders["uses"] == (
        "- load management\n- Pause Charging For")


@pytest.mark.asyncio
async def test_the_names_are_in_the_homes_language(sem_real_hass):
    """A switch, a select and an options field are named as Home Assistant
    names them; a settings row as the SEM dashboard names it."""
    hass = sem_real_hass
    _sem(hass, **{key: value for key, (value, _name) in ON.items()})
    features = of_kind(KIND_FEATURE)

    english = await going_away.feature_names(hass, features)
    assert english == {key: name for key, (_v, name) in ON.items()}

    hass.config.language = "de"
    german = json.loads(_read("translations/de.json"))
    names = await going_away.feature_names(hass, features)
    assert names == {
        SWITCH: german["entity"]["switch"]["export_guard_enabled"]["name"],
        ROW: json.loads(
            _read("dashboard/translations.json"))["de"]["next_more_load_mgmt"],
        FIELD: german["options"]["step"]["settings_ev"][
            "data"]["minimum_solar_power"],
        SELECT: german["entity"]["select"]["pause_duration"]["name"],
    }
    assert all(names[key] != english[key] for key in ON)

    await async_check_going_away(hass)
    assert _issue(hass, FEATURES).translation_placeholders["uses"] == "\n".join(
        f"- {names[item.key]}" for item in features)

    # a language SEM has no texts for: the English names
    hass.config.language = "tlh"
    assert await going_away.feature_names(hass, features) == english


@pytest.mark.asyncio
async def test_a_name_that_cannot_be_read_falls_back_to_english():
    class _Hass:
        config = None

    names = await going_away.feature_names(_Hass(), of_kind(KIND_FEATURE))
    assert names == {key: name for key, (_v, name) in ON.items()}


# ── actions, against Home Assistant ──────────────────────────────────────

def _call(action: str, form: str = "service") -> dict:
    return {form: f"solar_energy_management.{action}",
            "data": {"device_id": "dishwasher"}}


async def _automation(hass, step: dict) -> None:
    assert await async_setup_component(hass, "automation", {"automation": {
        "alias": "mine", "trigger": {"platform": "event", "event_type": "x"},
        "action": step}})
    await hass.async_block_till_done()


async def _script(hass, step: dict) -> None:
    assert await async_setup_component(
        hass, "script", {"script": {"mine": {"sequence": [step]}}})
    await hass.async_block_till_done()


def _button(action: str) -> dict:
    return {"views": [{"path": "home", "cards": [{
        "type": "button", "name": "Run",
        "tap_action": {"action": "perform-action",
                       "perform_action": f"solar_energy_management.{action}"}}]}]}


@pytest.mark.asyncio
@pytest.mark.parametrize("form", ["service", "action"])
async def test_an_automation_calling_a_listed_action_raises_the_repair(hass, form):
    hass.services.async_register(DOMAIN, "old_action", lambda call: None)
    await _automation(hass, _call("old_action", form))
    name = "solar_energy_management.old_action"

    assert await async_check_going_away(hass) == {name: ["automation"]}

    issue = _issue(hass, ACTIONS)
    assert issue is not None
    assert issue.severity is ir.IssueSeverity.WARNING
    assert issue.is_fixable is False and issue.is_persistent is False
    assert issue.translation_key == ACTIONS
    assert issue.translation_placeholders == {
        "version": "2.5.0", "uses": f"- {name} (automation)"}
    assert issue.learn_more_url.endswith(
        "docs/TROUBLESHOOTING.md#sem-tells-you-before-it-removes-something-you-use")
    assert _issue(hass, SENSORS) is None and _issue(hass, FEATURES) is None


@pytest.mark.asyncio
async def test_a_script_calling_a_listed_action_raises_the_repair(hass):
    hass.services.async_register(DOMAIN, "old_action_two", lambda call: None)
    await _script(hass, _call("old_action_two"))

    assert await async_check_going_away(hass) == {
        "solar_energy_management.old_action_two": ["script"]}
    assert _issue(hass, ACTIONS).translation_placeholders["uses"] == (
        "- solar_energy_management.old_action_two (script)")


@pytest.mark.asyncio
async def test_a_dashboard_button_calling_a_listed_action_raises_the_repair(hass):
    await _dashboard(hass, "my-home", _button("old_backfill"))

    assert await async_check_going_away(hass) == {
        "solar_energy_management.old_backfill": ["dashboard"]}
    assert _issue(hass, ACTIONS).translation_placeholders["uses"] == (
        "- solar_energy_management.old_backfill (dashboard)")


@pytest.mark.asyncio
async def test_every_place_and_every_action_gets_one_line(hass):
    for action in ("old_action", "old_sync"):
        hass.services.async_register(DOMAIN, action, lambda call: None)
    await _automation(hass, _call("old_action"))
    await _script(hass, {"service": "solar_energy_management.old_sync"})
    await _dashboard(hass, "my-home", _button("old_action"))

    await async_check_going_away(hass)
    assert _issue(hass, ACTIONS).translation_placeholders["uses"] == (
        "- solar_energy_management.old_action (automation, dashboard)\n"
        "- solar_energy_management.old_sync (script)")


@pytest.mark.asyncio
async def test_an_action_that_is_not_listed_raises_nothing(hass):
    for action in ("export_session_history", "set_option", "old_action_now"):
        hass.services.async_register(DOMAIN, action, lambda call: None)
    await _automation(hass, _call("export_session_history"))
    # a longer name that only starts like a listed one is another action
    await _script(hass, _call("old_action_now"))
    await _dashboard(hass, "my-home", {"views": [{"cards": [
        {"type": "button", "tap_action": {
            "action": "perform-action",
            "perform_action": "solar_energy_management.set_option"}},
        # the bare word is not a call, and another integration's action is not ours
        {"type": "markdown", "content": "old_action, old_action_two"},
        {"type": "button", "tap_action": {
            "action": "perform-action", "perform_action": "other.old_action"}},
    ]}]})

    assert await async_check_going_away(hass) == {}
    assert _issue(hass, ACTIONS) is None


@pytest.mark.asyncio
async def test_the_sem_dashboard_does_not_count_for_actions(hass):
    from custom_components.solar_energy_management.features.dashboard_generator import (
        NEXT_DASHBOARD_PATH,
    )
    await _dashboard(hass, NEXT_DASHBOARD_PATH, _button("old_action"))
    assert await async_check_going_away(hass) == {}
    assert _issue(hass, ACTIONS) is None


@pytest.mark.asyncio
async def test_the_action_repair_is_cleared_when_the_call_is_gone(hass):
    board = await _dashboard(hass, "my-home", _button("old_action"))
    await async_check_going_away(hass)
    assert _issue(hass, ACTIONS) is not None

    await board.async_save(_button("set_option"))

    assert await async_check_going_away(hass) == {}
    assert _issue(hass, ACTIONS) is None


# ── the three Repairs side by side ───────────────────────────────────────

@pytest.mark.asyncio
async def test_all_three_repairs_stand_at_once_and_clear_one_by_one(hass, caplog):
    entry = _sem(hass, **{SELECT: "weekly"})
    sensor = _entity(hass)
    sensors_board = await _dashboard(hass, "mine", {"views": [{"cards": [
        {"type": "entities", "entities": [sensor]}]}]})
    actions_board = await _dashboard(hass, "garage", _button("old_action"))
    action = "solar_energy_management.old_action"

    with caplog.at_level(logging.DEBUG, logger=going_away.__name__):
        assert await async_check_going_away(hass) == {
            sensor: ["dashboard"], SELECT: ["on"], action: ["dashboard"]}
    assert [r.getMessage() for r in caplog.records
            if "going-away notice: sensors" in r.getMessage()] == [
        f"going-away notice: sensors 1 of 1 in use ({sensor}: dashboard), Repair raised; "
        "features 1 of 4 on (old_select), Repair raised; "
        f"actions 1 of 4 called ({action}: dashboard), Repair raised"]
    assert {key for key in (SENSORS, FEATURES, ACTIONS) if _issue(hass, key)} == {
        SENSORS, FEATURES, ACTIONS}
    assert _issue(hass, SENSORS).translation_placeholders["uses"] == f"- {sensor} (dashboard)"
    assert _issue(hass, FEATURES).translation_placeholders["uses"] == "- Pause Charging For"
    assert _issue(hass, ACTIONS).translation_placeholders["uses"] == f"- {action} (dashboard)"

    await actions_board.async_save(_button("set_option"))
    assert await async_check_going_away(hass) == {
        sensor: ["dashboard"], SELECT: ["on"]}
    assert _issue(hass, ACTIONS) is None
    assert _issue(hass, SENSORS) is not None and _issue(hass, FEATURES) is not None

    hass.config_entries.async_update_entry(entry, options={SELECT: "off"})
    assert await async_check_going_away(hass) == {sensor: ["dashboard"]}
    assert _issue(hass, FEATURES) is None and _issue(hass, SENSORS) is not None

    await sensors_board.async_save({"views": []})
    assert await async_check_going_away(hass) == {}
    assert all(_issue(hass, key) is None for key in (SENSORS, FEATURES, ACTIONS))


@pytest.mark.asyncio
async def test_a_check_that_ends_after_unload_leaves_all_three_alone(hass, caplog):
    _sem(hass, **{ROW: True})
    await _dashboard(hass, "my-home", _button("old_action"))
    with caplog.at_level(logging.DEBUG, logger=going_away.__name__):
        found = await async_check_going_away(hass, active=lambda: False)
    assert set(found) == {ROW, "solar_energy_management.old_action"}
    assert all(_issue(hass, key) is None for key in (SENSORS, FEATURES, ACTIONS))
    # the three of this file's table, and the settings' one (#1528)
    assert caplog.text.count("Repair left alone (SEM was unloaded)") == 4


# ── when it runs ─────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_a_switch_flipped_without_a_reload_arms_one_check(hass, monkeypatch):
    """SEM's switches and selects store a flip in the config entry and skip
    the reload. Home Assistant then calls the entry's update listeners."""
    entry = _sem(hass)
    run = _Scheduled(hass, monkeypatch, entry)
    try:
        await run.first_check()
        assert _issue(hass, FEATURES) is None

        hass.config_entries.async_update_entry(entry, options={SWITCH: True})
        await hass.async_block_till_done()
        assert run.checks == 1                                # armed, not run yet
        await run.after(going_away.RECHECK_DELAY_S + 1)
        assert run.checks == 2
        assert _issue(hass, FEATURES).translation_placeholders["uses"] == (
            "- Export guard")

        hass.config_entries.async_update_entry(entry, options={SWITCH: False})
        await run.after(going_away.RECHECK_DELAY_S + 1)
        assert run.checks == 3 and _issue(hass, FEATURES) is None
    finally:
        run.unload()


@pytest.mark.asyncio
async def test_another_setting_stored_arms_nothing(hass, monkeypatch):
    """SEM stores sliders, modes and learned values in the same entry."""
    entry = _sem(hass, **{SELECT: "all"})
    run = _Scheduled(hass, monkeypatch, entry)
    try:
        await run.first_check()
        assert _issue(hass, FEATURES) is not None

        for target in (12, 14, 16):
            hass.config_entries.async_update_entry(
                entry, options={SELECT: "all", "daily_ev_target": target})
        hass.config_entries.async_update_entry(entry, title="My SEM")
        # one "on" option for another: still on, nothing new to say
        hass.config_entries.async_update_entry(entry, options={SELECT: "weekly"})
        await run.after(going_away.RECHECK_DELAY_S + 1)
        assert run.checks == 1 and _issue(hass, FEATURES) is not None
    finally:
        run.unload()


@pytest.mark.asyncio
async def test_a_burst_of_flips_gives_one_check_and_none_before_the_first(
        hass, monkeypatch):
    entry = _sem(hass)
    run = _Scheduled(hass, monkeypatch, entry)
    try:
        hass.config_entries.async_update_entry(entry, options={SWITCH: True})
        await run.after(going_away.RECHECK_DELAY_S + 1)
        assert run.checks == 0 and _issue(hass, FEATURES) is None   # too early

        await run.first_check()                                     # it reads the flip
        assert _issue(hass, FEATURES) is not None

        hass.config_entries.async_update_entry(
            entry, options={SWITCH: True, SELECT: "all"})
        hass.config_entries.async_update_entry(
            entry, options={SWITCH: False, SELECT: "all"})
        hass.config_entries.async_update_entry(
            entry, options={SWITCH: False, SELECT: "all", ROW: True})
        await run.after(going_away.RECHECK_DELAY_S + 1)
        assert run.checks == 2
        assert _issue(hass, FEATURES).translation_placeholders["uses"] == (
            "- load management\n- Pause Charging For")
    finally:
        run.unload()


@pytest.mark.asyncio
async def test_unload_keeps_all_three_repairs_and_stops_listening(hass, monkeypatch):
    entry = _sem(hass, **{FIELD: True})
    sensor = _entity(hass)
    await _dashboard(hass, "my-home", {"views": [{"cards": [
        {"type": "entities", "entities": [sensor]},
        *_button("old_action_two")["views"][0]["cards"]]}]})
    run = _Scheduled(hass, monkeypatch, entry)
    try:
        await run.first_check()
        assert all(_issue(hass, key) for key in (SENSORS, FEATURES, ACTIONS))

        run.unload()
        # (review) kept at unload, so a reload does not drop the user's "Ignore"
        assert all(_issue(hass, key) for key in (SENSORS, FEATURES, ACTIONS))

        hass.config_entries.async_update_entry(
            entry, options={FIELD: False})
        await run.after(going_away.RECHECK_DELAY_S + 1)
        assert run.checks == 1                               # nobody listens now
        going_away.clear_all(hass)                           # a removed SEM clears them
        assert all(_issue(hass, key) is None for key in (SENSORS, FEATURES, ACTIONS))
    finally:
        run.unload()


def test_a_flip_is_stored_in_the_entry_without_a_reload():
    """What the update listener relies on: the switch and the select write
    the entry themselves and arm the reload skip first."""
    for path, start in (("switch.py", "    def _persist_flag("),
                        ("select.py", "    async def async_select_option(")):
        body = _read(path).split(start, 1)[1].split("\n    def ", 1)[0]
        assert "_skip_options_reload = " in body, path
        assert "config_entries.async_update_entry(" in body, path
    assert "entry.add_update_listener(_options_changed)" in _read("going_away.py")


# ── the words ────────────────────────────────────────────────────────────

def test_both_repairs_have_their_words_in_every_language():
    texts = _texts()
    english = texts["strings.json"]
    for name, issues in texts.items():
        for key in (FEATURES, ACTIONS):
            title, text = issues[key]["title"], issues[key]["description"]
            assert title and "\n\n{uses}\n\n" in text, (name, key)
            assert set(re.findall(r"\{(\w+)\}", text)) == {"version", "uses"}, (name, key)
            assert "{" not in title, (name, key)
            # the last sentence says where to ask for it to stay
            assert "GitHub" in text.split("\n\n")[-1], (name, key)
            assert "{version}" in text.split("\n\n")[0], (name, key)
            if name not in ("strings.json", "en.json"):
                assert text != english[key]["description"], (name, key)
                assert title != english[key]["title"], (name, key)
        assert issues[FEATURES]["title"] != issues[ACTIONS]["title"], name
        assert issues[FEATURES]["title"] != issues[SENSORS]["title"], name
        assert issues[ACTIONS]["title"] != issues[SENSORS]["title"], name
    assert texts["en.json"][FEATURES] == english[FEATURES]
    assert texts["en.json"][ACTIONS] == english[ACTIONS]


def test_the_english_texts_use_plain_words():
    english = _texts()["strings.json"]
    assert english[FEATURES] == {
        "title": "Features you use will be removed",
        "description": (
            "These SEM features are switched on here and will be removed in SEM "
            "{version}:\n\n{uses}\n\nThey are off by default. If you still need "
            "one, tell us in an issue on GitHub before then.")}
    assert english[ACTIONS] == {
        "title": "Actions you use will be removed",
        "description": (
            "These SEM actions will be removed in SEM {version}. You still call "
            "them in an automation, a script or a dashboard:\n\n{uses}\n\nIf you "
            "still need one, tell us in an issue on GitHub before then.")}
    for key in (FEATURES, ACTIONS):
        assert "deprecat" not in json.dumps(english[key]).lower()


#: the four actions this release removed
REMOVED_ACTIONS = ("schedule_appliance", "cancel_appliance_schedule",
                   "sync_priorities_from_dashboard", "backfill_forecast_ledger")


def _removal_section() -> str:
    text = _read("docs/TROUBLESHOOTING.md")
    return text.split(
        "### SEM tells you before it removes something you use", 1)[1].split(
        "\n## ", 1)[0]


def test_the_docs_have_one_section_that_says_what_to_do():
    """One section for the notices. Nothing is listed to go next (#1528: the
    16 settings no screen showed went in 2.5), and what went is listed with
    what to use instead."""
    text = _read("docs/TROUBLESHOOTING.md")
    section = _removal_section()
    assert "\n### " not in section
    for gone in ("### A sensor you use will be removed",
                 "### A feature you use will be removed",
                 "### An action you use will be removed"):
        assert gone not in text, gone
    assert "**Going in" not in section
    assert "**Removed in 2.5.** 16 settings that no screen showed." in section
    assert "GitHub" in section
    assert "deprecat" not in section.lower()
    # every feature that will go is named there; none stands in the table now
    for item in _real(KIND_FEATURE):
        assert f"**{item.name.split(' (')[0]}**" in section, item.key
    for key in (SENSORS, FEATURES, ACTIONS):
        assert f"`{key}`" in text, key


def test_the_docs_list_what_this_release_removed():
    section = _removal_section()
    for feature in ("Battery charge pacing", "VPP dispatch",
                    "Curtailment probe", "Hints", "Fixed per month"):
        assert f"| {feature}" in section or f"**{feature}**" in section, feature
    for action in REMOVED_ACTIONS:
        assert f"`{action}`" in section, action
    # 21 of #1522 and those of #1527 (tests/test_1527_sensors_removed.py)
    assert section.count("`sensor.sem_") == 53
    assert "| Use instead |" in section


def test_a_repair_of_an_older_version_still_finds_its_place():
    """A Repair raised by the version that announced the removals links to
    one of the three old anchors. The page keeps them, on the one section."""
    text = _read("docs/TROUBLESHOOTING.md")
    head = text.split(
        "### SEM tells you before it removes something you use", 1)[0]
    last_lines = head.rstrip().splitlines()[-3:]
    assert last_lines == [
        '<a id="a-sensor-you-use-will-be-removed"></a>',
        '<a id="a-feature-you-use-will-be-removed"></a>',
        '<a id="an-action-you-use-will-be-removed"></a>']
