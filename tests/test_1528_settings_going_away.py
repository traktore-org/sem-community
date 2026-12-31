"""(#1528) A home is told one release ahead when a setting it changed by
hand will go.

Sixteen settings have no row on any screen: no number entity, no page of
the options flow, no row on a card. Only the ``set_option`` action can
change one. They go in the next release, and SEM then uses its own value.
A home that holds another value gets ONE Repair that names each such
setting, the value it holds and the value SEM will use.

Pinned here:

* the table: each key is read by the code with exactly the value the table
  calls SEM's own, and no screen offers it;
* the Repair: raised for a changed value, for text and for a stored null,
  not for SEM's own number as ``5`` or ``5.0``, cleared when the value is
  SEM's own again;
* the check runs again when a listed setting changes, and only then;
* the text exists in every language with both of its blanks.

Nothing is removed and no decision reads this module.
"""
from __future__ import annotations

import importlib
import json
import logging
import re
from pathlib import Path
from types import SimpleNamespace

import pytest
from homeassistant.helpers import issue_registry as ir

from custom_components.solar_energy_management import going_away
from custom_components.solar_energy_management.const import DOMAIN
from custom_components.solar_energy_management.coordinator.battery_adapters import (
    HIDDEN_SETTINGS,
)
from custom_components.solar_energy_management.going_away import (
    CHANGED, GOING_AWAY, GONE_IN, KIND_SETTING, async_check_going_away, of_kind,
)
from custom_components.solar_energy_management.tests.ha_plugin import (
    MockConfigEntry,
)

from .test_1522_going_away_notice import _Scheduled

_ROOT = Path(__file__).resolve().parents[1]
_PACKAGE = "custom_components.solar_energy_management"
SETTINGS = "settings_going_away"
OTHERS = ("sensors_going_away", "features_going_away", "actions_going_away")
#: the real table: these are real option keys, so the tests run on it
REAL = tuple(item for item in GOING_AWAY if item.kind == KIND_SETTING)
#: the settings with one value of SEM's own, and the one SEM works out
FIXED = tuple(item for item in REAL if item.default is not None)
WORKED_OUT = tuple(item for item in REAL if item.default is None)
#: where a named default lives
_CONSTANTS = (f"{_PACKAGE}.coordinator.charge_stability", f"{_PACKAGE}.consts.core")
#: every place a user can change a setting
_SCREENS = ("number.py", "select.py", "switch.py", "config_flow.py", "strings.json",
            "services.yaml", "dashboard/sem_next_template.yaml")


def _python_sources() -> dict:
    return {p: p.read_text(encoding="utf-8") for p in _ROOT.rglob("*.py")
            if "tests" not in p.relative_to(_ROOT).parts
            and "scripts" not in p.relative_to(_ROOT).parts
            and "node_modules" not in p.parts}


def _constant(name: str):
    for module in _CONSTANTS:
        found = getattr(importlib.import_module(module), name, None)
        if found is not None:
            return found
    raise AssertionError(f"{name} is in none of {_CONSTANTS}")


def _another(item):
    """A value that is not SEM's own."""
    if isinstance(item.default, bool):
        return not item.default
    if item.default is None:
        return 1.5
    return item.default + 1


def _issue(hass, issue_id: str = SETTINGS):
    return ir.async_get(hass).async_get_issue(DOMAIN, issue_id)


def _sem(hass, data=None, **options) -> MockConfigEntry:
    """SEM's config entry, as a default install has it, plus ``options``."""
    entry = MockConfigEntry(
        domain=DOMAIN, title="SEM", options=options,
        data={"observer_mode": True, "daily_ev_target": 10, **(data or {})})
    entry.add_to_hass(hass)
    return entry


# ── the table ────────────────────────────────────────────────────────────

def test_the_table_holds_sixteen_settings_one_release_and_no_key_twice():
    assert len(REAL) == 16 and len(FIXED) == 15 and len(WORKED_OUT) == 1
    # a brand adapter's own setting comes from the adapters, not from the
    # generic table (#855)
    assert len(going_away._SETTINGS) == 14 and len(HIDDEN_SETTINGS) == 1
    assert {key for key, _own in HIDDEN_SETTINGS} <= {item.key for item in FIXED}
    assert {item.gone_in for item in REAL} == {GONE_IN}
    assert {item.platform for item in REAL} == {"option"}
    keys = [item.key for item in GOING_AWAY]
    assert len(keys) == len(set(keys))
    assert of_kind(KIND_SETTING) == REAL


@pytest.mark.parametrize("item", FIXED, ids=lambda item: item.key)
def test_the_code_reads_the_setting_with_the_value_the_table_names(item):
    """Every ``config.get("<key>", <default>)`` in the code names the value
    the table calls SEM's own: as a literal, or as a constant that holds it."""
    reads = []
    for text in _python_sources().values():
        reads += re.findall(rf'"{item.key}",\s*([A-Za-z_0-9.]+)\s*\)', text)
    assert reads, f"no read of {item.key} with a default was found"
    for token in reads:
        value = _constant(token) if token.startswith("DEFAULT_") else json.loads(
            token.lower() if token in ("True", "False") else token)
        assert value == item.default and type(value) is type(item.default), (
            item.key, token)


@pytest.mark.parametrize("item", WORKED_OUT, ids=lambda item: item.key)
def test_the_worked_out_setting_is_read_without_a_default(item):
    """SEM works the value out when nothing is stored, so the read passes
    "not stored" on and the table says what SEM uses then."""
    reads = [text for text in _python_sources().values()
             if f'.get("{item.key}")' in text]
    assert reads and item.name
    budget = importlib.import_module(f"{_PACKAGE}.coordinator.spendable_budget")
    assert item.name == f"1.0–{budget.DEFAULT_PESSIMISM}"


@pytest.mark.parametrize("item", REAL, ids=lambda item: item.key)
def test_no_screen_offers_the_setting(item):
    for name in _SCREENS:
        text = (_ROOT / name).read_text(encoding="utf-8")
        if name.endswith(".py"):                    # a comment may name it
            assert f'"{item.key}"' not in text and f"'{item.key}'" not in text, name
        else:
            assert item.key not in re.findall(r"[A-Za-z_0-9]+", text), name
    for path in (_ROOT / "dashboard" / "card" / "src").rglob("*.js"):
        assert item.key not in path.read_text(encoding="utf-8"), path.name
    for path in (_ROOT / "translations").glob("*.json"):
        assert f'"{item.key}"' not in path.read_text(encoding="utf-8"), path.name


# ── the Repair, against Home Assistant ───────────────────────────────────

@pytest.mark.asyncio
async def test_a_default_install_raises_nothing(hass):
    _sem(hass)
    assert going_away.settings_changed(hass) == []
    assert await async_check_going_away(hass) == {}
    assert _issue(hass) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("item", REAL, ids=lambda item: item.key)
async def test_a_changed_setting_raises_the_repair_with_both_values(hass, item):
    held = _another(item)
    _sem(hass, **{item.key: held})

    assert await async_check_going_away(hass) == {item.key: [CHANGED]}

    issue = _issue(hass)
    assert issue is not None
    assert issue.severity is ir.IssueSeverity.WARNING
    assert issue.is_fixable is False and issue.is_persistent is False
    assert issue.translation_key == SETTINGS
    own = item.name or json.dumps(item.default)
    assert issue.translation_placeholders == {
        "version": "2.5.0", "uses": f"- {item.key}: {json.dumps(held)} ({own})"}
    assert issue.learn_more_url.endswith(
        "docs/TROUBLESHOOTING.md#sem-tells-you-before-it-removes-something-you-use")
    assert all(_issue(hass, other) is None for other in OTHERS)


@pytest.mark.asyncio
@pytest.mark.parametrize("item", FIXED, ids=lambda item: item.key)
async def test_sems_own_value_under_another_type_raises_nothing(hass, item):
    """The action stores what it is given: ``5`` or ``5.0``."""
    same = ([item.default, int(item.default)] if isinstance(item.default, bool)
            else [item.default, float(item.default), -0.0 + item.default])
    for value in same:
        entry = _sem(hass, **{item.key: value})
        assert await async_check_going_away(hass) == {}, repr(value)
        assert _issue(hass) is None
        await hass.config_entries.async_remove(entry.entry_id)


@pytest.mark.asyncio
async def test_a_stored_null_counts_where_sem_has_one_value_of_its_own(hass):
    """``config.get(key, default)`` gives the stored null, not the default:
    such a home does not run on SEM's own value today."""
    _sem(hass, **{item.key: None for item in REAL})
    found = await async_check_going_away(hass)
    assert list(found) == [item.key for item in FIXED]
    assert "- peak_hysteresis: null (0.2)" in (
        _issue(hass).translation_placeholders["uses"].splitlines())


@pytest.mark.asyncio
async def test_null_clears_the_setting_sem_works_out(hass):
    """Null there means "work it out", which is what SEM does from 2.5 on."""
    entry = _sem(hass, forecast_pessimism=1.2)
    assert await async_check_going_away(hass) == {"forecast_pessimism": [CHANGED]}
    hass.config_entries.async_update_entry(entry, options={"forecast_pessimism": None})
    assert await async_check_going_away(hass) == {}
    assert _issue(hass) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("held", [
    "2", " 2 ", "2.0", float("nan"), float("inf"), [2], "",
    pytest.param(10 ** 400, id="too-large-to-compare"),
    pytest.param(10 ** 5000, id="too-large-to-write"),
])
async def test_text_and_odd_numbers_are_never_sems_own_value(hass, held):
    """Some readers take the stored value as it is, so ``"2"`` is not 2. A
    number too large to compare must not silence the other settings."""
    _sem(hass, ev_ramp_rate_amps=held, peak_hysteresis=0.5)
    assert going_away.settings_changed(hass) != []
    assert set(await async_check_going_away(hass)) == {
        "ev_ramp_rate_amps", "peak_hysteresis"}


@pytest.mark.asyncio
@pytest.mark.parametrize("held", [
    pytest.param(10 ** 400, id="too-large-to-compare"),
    pytest.param(10 ** 5000, id="too-large-to-write"),
    pytest.param(-(10 ** 5000), id="negative-too-large-to-write"),
])
async def test_a_number_too_large_does_not_stop_the_notices(hass, monkeypatch, held):
    """Setup reads the held values once. A value Python cannot compare, or
    cannot even write out, must not keep the first check from running."""
    entry = _sem(hass, ev_ramp_rate_amps=held)
    assert going_away._settings_held(hass)                   # does not raise
    run = _Scheduled(hass, monkeypatch, entry)
    try:
        await run.first_check()
        assert _issue(hass).translation_placeholders["uses"].startswith(
            "- ev_ramp_rate_amps: ")
    finally:
        run.unload()


@pytest.mark.asyncio
async def test_a_stored_nan_arms_no_check_by_itself(hass, monkeypatch):
    """NaN is not equal to itself; it must not read as a change each time."""
    entry = _sem(hass, ev_ramp_rate_amps=float("nan"))
    run = _Scheduled(hass, monkeypatch, entry)
    try:
        await run.first_check()
        hass.config_entries.async_update_entry(
            entry, options={"ev_ramp_rate_amps": float("nan"), "daily_ev_target": 12})
        await run.after(going_away.RECHECK_DELAY_S + 1)
        assert run.checks == 1
    finally:
        run.unload()


@pytest.mark.asyncio
async def test_a_value_that_is_no_number_counts_as_changed(hass):
    _sem(hass, ev_ramp_rate_amps="fast")
    assert await async_check_going_away(hass) == {"ev_ramp_rate_amps": [CHANGED]}
    assert _issue(hass).translation_placeholders["uses"] == (
        '- ev_ramp_rate_amps: "fast" (2)')


@pytest.mark.asyncio
async def test_a_switch_counts_the_way_the_code_reads_it(hass):
    """``battery_replan_on_ev_change`` is read by truth: 0 is off, 1 is on."""
    _sem(hass, battery_replan_on_ev_change=0)
    assert await async_check_going_away(hass) == {
        "battery_replan_on_ev_change": [CHANGED]}
    assert _issue(hass).translation_placeholders["uses"] == (
        "- battery_replan_on_ev_change: 0 (true)")


@pytest.mark.asyncio
async def test_setting_sems_own_value_clears_the_repair(hass):
    entry = _sem(hass, peak_hysteresis=0.5)
    await async_check_going_away(hass)
    assert _issue(hass).translation_placeholders["uses"] == "- peak_hysteresis: 0.5 (0.2)"

    hass.config_entries.async_update_entry(entry, options={"peak_hysteresis": 0.2})

    assert await async_check_going_away(hass) == {}
    assert _issue(hass) is None


@pytest.mark.asyncio
async def test_several_settings_are_listed_in_table_order(hass):
    _sem(hass, peak_hysteresis=0.4, ev_ramp_rate_amps=4, forecast_pessimism=1.0,
         battery_forecast_confidence=0.6)
    found = await async_check_going_away(hass)
    assert list(found) == ["battery_forecast_confidence", "ev_ramp_rate_amps",
                           "peak_hysteresis", "forecast_pessimism"]
    assert _issue(hass).translation_placeholders["uses"] == (
        "- battery_forecast_confidence: 0.6 (0.8)\n"
        "- ev_ramp_rate_amps: 4 (2)\n"
        "- peak_hysteresis: 0.4 (0.2)\n"
        "- forecast_pessimism: 1.0 (1.0–1.2)")


@pytest.mark.asyncio
async def test_the_options_decide_over_the_install_choice(hass):
    _sem(hass, data={"ev_min_block_minutes": 30}, ev_min_block_minutes=15)
    assert await async_check_going_away(hass) == {}

    _sem(hass, data={"ev_min_change_amps": 3})
    assert await async_check_going_away(hass) == {"ev_min_change_amps": [CHANGED]}


@pytest.mark.asyncio
async def test_a_disabled_sem_is_not_read(hass):
    entry = _sem(hass, ev_ramp_rate_amps=4)
    await hass.config_entries.async_set_disabled_by(
        entry.entry_id, __import__(
            "homeassistant.config_entries", fromlist=["ConfigEntryDisabler"]
        ).ConfigEntryDisabler.USER)
    assert going_away.settings_changed(hass) == []


@pytest.mark.asyncio
async def test_the_log_says_what_was_found_and_done(hass, caplog):
    entry = _sem(hass, ev_ramp_rate_amps=4)
    with caplog.at_level(logging.DEBUG, logger=going_away.__name__):
        await async_check_going_away(hass)
        hass.config_entries.async_update_entry(entry, options={})
        await async_check_going_away(hass)
    assert [r.getMessage() for r in caplog.records
            if "going-away notice: settings" in r.getMessage()] == [
        "going-away notice: settings 1 of 16 changed (ev_ramp_rate_amps=4), Repair raised",
        "going-away notice: settings 0 of 16 changed, Repair cleared"]


@pytest.mark.asyncio
async def test_a_check_that_ends_after_unload_leaves_the_repair_alone(hass):
    _sem(hass, ev_ramp_rate_amps=4)
    found = await async_check_going_away(hass, active=lambda: False)
    assert found == {"ev_ramp_rate_amps": [CHANGED]}
    assert _issue(hass) is None


@pytest.mark.asyncio
async def test_a_removed_sem_clears_the_repair(hass):
    _sem(hass, ev_ramp_rate_amps=4)
    await async_check_going_away(hass)
    assert _issue(hass) is not None
    going_away.clear_all(hass)
    assert _issue(hass) is None


def test_options_that_cannot_be_read_raise_nothing():
    def _broken(_domain):
        raise RuntimeError("no entries")

    unreadable = SimpleNamespace(config_entries=SimpleNamespace(async_entries=_broken))
    assert going_away.settings_changed(unreadable) == []


# ── when it runs ─────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_a_listed_setting_stored_without_a_reload_arms_one_check(
        hass, monkeypatch):
    entry = _sem(hass)
    run = _Scheduled(hass, monkeypatch, entry)
    try:
        await run.first_check()
        assert _issue(hass) is None

        hass.config_entries.async_update_entry(entry, options={"ev_ramp_rate_amps": 4})
        await hass.async_block_till_done()
        assert run.checks == 1                                # armed, not run yet
        await run.after(going_away.RECHECK_DELAY_S + 1)
        assert run.checks == 2
        assert _issue(hass).translation_placeholders["uses"] == "- ev_ramp_rate_amps: 4 (2)"

        # another value of the same setting: the Repair must name the new one
        hass.config_entries.async_update_entry(entry, options={"ev_ramp_rate_amps": 6})
        await run.after(going_away.RECHECK_DELAY_S + 1)
        assert run.checks == 3
        assert _issue(hass).translation_placeholders["uses"] == "- ev_ramp_rate_amps: 6 (2)"

        # the same digits as text: another value, the Repair must show it
        hass.config_entries.async_update_entry(entry, options={"ev_ramp_rate_amps": "6"})
        await run.after(going_away.RECHECK_DELAY_S + 1)
        assert run.checks == 4
        assert _issue(hass).translation_placeholders["uses"] == (
            '- ev_ramp_rate_amps: "6" (2)')

        hass.config_entries.async_update_entry(entry, options={"ev_ramp_rate_amps": 2})
        await run.after(going_away.RECHECK_DELAY_S + 1)
        assert run.checks == 5 and _issue(hass) is None
    finally:
        run.unload()


@pytest.mark.asyncio
async def test_another_setting_stored_arms_nothing(hass, monkeypatch):
    """SEM stores sliders, modes and learned values in the same entry."""
    entry = _sem(hass, ev_ramp_rate_amps=4)
    run = _Scheduled(hass, monkeypatch, entry)
    try:
        await run.first_check()
        assert _issue(hass) is not None

        for target in (12, 14, 16):
            hass.config_entries.async_update_entry(
                entry, options={"ev_ramp_rate_amps": 4, "daily_ev_target": target})
        # the same value under another type: nothing new to say
        hass.config_entries.async_update_entry(entry, options={"ev_ramp_rate_amps": 4.0})
        await run.after(going_away.RECHECK_DELAY_S + 1)
        assert run.checks == 1 and _issue(hass) is not None
    finally:
        run.unload()


# ── the text ─────────────────────────────────────────────────────────────

def _languages() -> dict:
    files = {"strings": _ROOT / "strings.json"}
    files.update({p.stem: p for p in (_ROOT / "translations").glob("*.json")})
    return {name: json.loads(path.read_text(encoding="utf-8"))["issues"]
            for name, path in files.items()}


def test_every_language_has_the_text_with_both_blanks():
    languages = _languages()
    assert len(languages) == 17                      # strings.json and 16 languages
    for name, issues in languages.items():
        text = issues[SETTINGS]
        assert text["title"].strip(), name
        assert re.findall(r"\{(\w+)\}", text["description"]) == ["version", "uses"], name
        assert "set_option" in text["description"], name
    assert languages["strings"][SETTINGS] == languages["en"][SETTINGS]
    titles = {name: issues[SETTINGS]["title"] for name, issues in languages.items()
              if name not in ("strings", "en")}
    assert len(set(titles.values())) == len(titles)    # none left in another's words
    assert languages["en"][SETTINGS]["title"] not in titles.values()


def test_the_user_doc_says_what_goes_and_how_the_repair_reads():
    page = (_ROOT / "docs" / "TROUBLESHOOTING.md").read_text(encoding="utf-8")
    section = page.split("### SEM tells you before it removes something you use")[1]
    section = section.split("\n### ")[0]
    assert f"**Going in {GONE_IN[:3]}.** 16 settings that no screen shows." in section
    assert "`set_option`" in section and "in brackets" in section
    assert "For `forecast_pessimism` set `null`" in section
    assert "`settings_going_away`" in page
