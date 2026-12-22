"""(#1522) Every text in ``dashboard/translations.json`` is used.

The file had grown to 2,614 keys in 16 languages; 370 of them were read by
nothing (texts of the retired dashboard, renamed keys left behind). Each one
costs 16 translations and ships to every browser.

A key counts as used when one of these holds:

1. Its name stands in a card source (``dashboard/card/src``), the dashboard
   template (``dashboard/*.yaml``) or Python that is not a test.
2. The code can build it from a fixed piece plus a value — ``BUILT`` below.
3. The server reads it by its English text: ``_translate_dashboard`` swaps
   the template's texts, ``dashboard_migration`` knows the old view titles.
4. Another test needs it — ``KEPT_FOR_TESTS`` below.

The generator (``dashboard/card/build_localize.py``) treats no key specially,
and the built bundle (``dashboard/card/dist``) holds no texts, so neither is
read here.

A new key this test reports is either unused (delete it from
``translations.json`` and run ``scripts/regenerate_localize.py``) or built in
a new way (add a line to ``BUILT`` naming the piece and the place).
"""
from __future__ import annotations

import ast
import json
import os
import re
from functools import lru_cache
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
CATALOGUE = ROOT / "dashboard" / "translations.json"
CARD_SRC = ROOT / "dashboard" / "card" / "src"

#: Folders whose Python is not the product: tests, build output, local scratch.
_SKIP_DIRS = frozenset({
    "tests", "node_modules", "dist", "graphify-out", "__pycache__", "logs", "tmp",
})

#: Keys the code builds while it runs. Each line: the keys it gives, the
#: piece that stands in the source, and where. A piece that is gone from the
#: source fails the second test, so a line cannot outlive its code.
BUILT = (
    # codeText(t, prefix, code) and _tCode(prefix, code): prefix + a code SEM sends
    (r"battery_mode_.+", "'battery_mode_'", "util/next-devices-battery.js, sem-next-plan-card.js"),
    (r"battery_mode_.+", "`battery_mode_${", "sem-simulation-card.js"),
    (r"charge_mode_.+", "'charge_mode_'", "util/charger-questions.js, util/next-strategy-reason.js"),
    (r"charge_mode_hint_.+", "'charge_mode_hint_'", "util/next-devices-charger.js (+ strategy + '_surplus' …)"),
    (r"config_check_.+", "'config_check_'", "sem-next-setup-panel.js"),
    (r"hp_cop_source_.+", "'hp_cop_source_'", "util/next-devices-load.js"),
    (r"next_fresh_.+", "'next_fresh_'", "sem-next-system-card.js"),
    (r"next_health_.+", "'next_health_'", "sem-next-insights-card.js"),
    (r"next_override_.+", "'next_override_'", "sem-next-plan-card.js"),
    (r"next_status_.+", "'next_status_'", "sem-next-plan-card.js"),
    (r"overnight_.+", "'overnight_'", "util/next-devices-load.js"),
    (r"pacing_.+", "'pacing_'", "util/next-devices-battery.js"),
    (r"phase_mode_.+", "'phase_mode_'", "util/next-devices-charger.js"),
    (r"planning_phase_.+", "'planning_phase_'", "util/next-devices-battery.js"),
    # a list of values mapped to label keys
    (r"config_ext_ctrl_mode_.+", "'config_ext_ctrl_mode_'", "util/next-settings.js"),
    (r"config_fee_model_.+", "'config_fee_model_'", "util/next-settings.js"),
    (r"config_hp_step_down_.+", "'config_hp_step_down_'", "util/next-settings.js"),
    (r"config_price_basis_.+", "'config_price_basis_'", "util/next-settings.js"),
    (r"config_setpoint_model_.+", "'config_setpoint_model_'", "util/next-settings.js"),
    (r"config_value_preset_.+", "'config_value_preset_'", "util/next-settings.js"),
    (r"config_hp_relay.+_(on|off)", "`config_hp_relay${n}_", "util/next-settings.js"),
    (r"next_now_end_.+", "'next_now_end_'", "util/next-devices-charger.js"),
    (r"next_energy_row_.+", "'next_energy_row_'", "util/energy-setup.js (+ a gap's kind)"),
    (r"sim_preset_.+", "`sim_preset_${", "sem-simulation-card.js"),
    # prefix + a code from the plan or the decision log
    (r"energy_plan_review_.+", "'energy_plan_review_'", "util/next-review.js"),
    (r"energy_plan_why_.+", "'energy_plan_why_'", "sem-next-plan-card.js"),
    (r"energy_plan_whyc_.+", "'energy_plan_whyc_'", "sem-next-plan-card.js"),
    (r"next_act_.+", "`next_act_${", "util/why-rows.js"),
    (r"next_reason_.+", "'next_reason_'", "sem-next-plan-card.js"),
    (r"next_role_.+", "'next_role_'", "sem-next-setup-panel.js"),
    (r"pause_duration_.+", "'pause_duration_'", "util/next-devices-charger.js"),
    (r"plan_note_.+", "'plan_note_'", "util/plan-notes.js"),
    (r"plan_why_.+", "`plan_why_${", "sem-next-plan-card.js"),
    (r"why_kind_.+", "`why_kind_${", "util/why-rows.js; plain_reasons.py reads the same prefix"),
    (r"why_reason_.+", "'why_reason_'", "util/plan-no-ask.js, util/why-rows.js"),
    (r"why_reason_.+", 'KEY_PREFIX = "why_reason_"', "coordinator/reason_codes.py (the logbook)"),
    (r"why_short_.+", "'why_short_'", "util/why-rows.js"),
    (r"why_verb_.+", "`why_verb_${", "util/why-rows.js"),
    # a key + '_plain' when the sentence has no time
    (r"hq_plan_(above|below)_no_hour_plain", "'_plain'", "util/next-lead.js, sem-next-plan-card.js"),
)

#: Keys nothing shows any more, kept only because a test asks for them. When
#: that test stops asking, drop the line here and delete the key.
KEPT_FOR_TESTS = {
    "tests/test_638_plan_surface.py": (
        "energy_plan_title", "energy_plan_fits", "energy_plan_yields", "energy_plan_idle",
        "energy_plan_takeover", "energy_plan_all_night", "energy_plan_all_night_short",
        "energy_plan_est", "energy_plan_legend_battery", "energy_plan_legend_grid",
        "energy_plan_legend_sun", "energy_plan_legend_cheap", "energy_plan_fleet_partial",
        "energy_plan_shadow_note", "energy_plan_kind_load", "energy_plan_today",
        "energy_plan_prices_final", "energy_plan_prices_preliminary",
        "energy_plan_prices_final_tip", "energy_plan_prices_preliminary_tip",
        "energy_plan_legend_surplus", "energy_plan_stamps_at", "energy_plan_tomorrow_asks",
        "energy_plan_provisional", "energy_plan_provisional_tip",
        "energy_plan_legend_battery_charge", "energy_plan_kind_comfort",
        "energy_plan_comfort_tip", "energy_plan_arbitrage", "energy_plan_arbitrage_tip",
        "energy_plan_strip_omitted",
    ),
    "tests/test_21_usability.py": (
        "config_ev_phase_switching", "config_help_ev_phase_switching",
        "config_inverter_ac_limit", "config_help_inverter_ac_limit",
        "config_section_battery_intelligence", "forecast_spending",
    ),
    "tests/test_628_sensor_sources_section.py": (
        "config_section_sensor_sources", "config_sources_intro",
        "config_help_grid_power_sensor", "config_sources_all_auto",
        "config_sources_overridden", "config_source_unavailable",
    ),
    "tests/test_812_device_tariff.py": (
        "device_tariff_section", "device_tariff_rate", "device_tariff_heat_pump",
        "config_help_hp_tariff_entity", "config_help_hp_tariff_meter",
    ),
    "tests/test_1077_import_and_export_value.py": (
        "config_value_preset", "config_help_feed_in_fee_tiers",
        "config_value_needs_spot_basis",
    ),
    "tests/test_716_peak_limit_unlimited.py": (
        "config_lm_unlimited", "config_help_lm_unlimited", "config_lm_unlimited_value",
    ),
    "tests/test_1090_negative_export_value.py": (
        "config_export_value_threshold", "config_help_export_value_threshold",
    ),
    "tests/test_464_per_charger_plan.py": ("plan_strip_title", "plan_strip_help"),
    "tests/test_944_stand_down_surface.py": ("charger_status_stood_down",),
    "tests/test_1019_hints_select.py": ("config_help_hints",),
    "tests/test_738_localize_split.py": ("comfort_section",),
    "tests/test_1040_calendar_schedule_field.py": ("config_help_tariff_schedule_entity",),
    "dashboard/card/test/next-devices.test.js": ("next_bat_sent_assist",),
    "dashboard/card/test/next-review-1118.test.js": (
        "next_batt_below_floor", "next_batt_above_floor",
    ),
    "dashboard/card/test/hvac-mode-select.test.js": ("comfort_hvac_mode", "comfort_hvac_hint"),
    "dashboard/card/test/battery-questions.test.js": ("zone_help_autostart", "bq_levels_here"),
    "dashboard/card/test/heater-questions.test.js": ("hq_more",),
    "dashboard/card/test/next-settings-rows.test.js": ("bq_may_assist",),
}

_NAME = re.compile(r"[A-Za-z0-9_]+")
_JINJA = re.compile(r"(\{\{.*?\}\}|\{%.*?%\})", re.DOTALL)


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


@lru_cache(maxsize=None)
def _english() -> dict:
    return json.loads(_read(CATALOGUE))["en"]


@lru_cache(maxsize=None)
def _sources() -> str:
    """Card sources, the dashboard template and every Python file that is not a test."""
    parts = [_read(p) for p in sorted(CARD_SRC.rglob("*.js"))]
    parts += [_read(p) for p in sorted((ROOT / "dashboard").glob("*.y*ml"))]
    for folder, dirs, files in os.walk(ROOT):
        dirs[:] = sorted(d for d in dirs if d not in _SKIP_DIRS and not d.startswith("."))
        parts += [_read(Path(folder) / f) for f in sorted(files) if f.endswith(".py")]
    return "\n".join(parts)


@lru_cache(maxsize=None)
def _names() -> frozenset:
    return frozenset(_NAME.findall(_sources()))


def _named(key: str) -> bool:
    """Rule 1. A key that is plain English ("Sol>Bat") must stand whole, in quotes."""
    if _NAME.fullmatch(key):
        return key in _names()
    return any(q + key + q in _sources() for q in "'\"`")


def _built(key: str) -> bool:
    """Rule 2."""
    return any(re.fullmatch(pattern, key) for pattern, _piece, _where in BUILT)


def _literal(path: Path, name: str):
    """The value of ``name = <literal>`` in a Python file (no import needed)."""
    for node in ast.walk(ast.parse(_read(path))):
        if (isinstance(node, ast.Assign) and len(node.targets) == 1
                and isinstance(node.targets[0], ast.Name) and node.targets[0].id == name):
            value = node.value
            if isinstance(value, ast.Call) and value.args:      # frozenset({...})
                value = value.args[0]
            return ast.literal_eval(value)
    raise AssertionError(f"{name} not found in {path.name}")


@lru_cache(maxsize=None)
def _read_by_text() -> tuple:
    """Rule 3: (texts matched whole, template texts with a Jinja part)."""
    fields = _literal(ROOT / "features" / "dashboard_generator.py", "translatable_fields")
    whole = set(_literal(ROOT / "dashboard_migration.py", "CLASSIC_VIEW_TITLES"))
    mixed = []

    def walk(node):
        if isinstance(node, dict):
            for field in fields:
                text = node.get(field)
                if not isinstance(text, str):
                    continue
                if "{{" in text or "{%" in text:
                    mixed.append(text)
                else:
                    whole.add(text)
            for child in node.values():
                walk(child)
        elif isinstance(node, list):
            for child in node:
                walk(child)

    for template in sorted((ROOT / "dashboard").glob("*.y*ml")):
        walk(yaml.safe_load(_read(template)))
    plain_parts = [part for text in mixed for part in _JINJA.split(text)[::2]]
    return frozenset(whole), tuple(plain_parts)


def _read_by_its_text(key: str) -> bool:
    english = _english()[key]
    whole, plain_parts = _read_by_text()
    if english in whole:
        return True
    # the same match the generator makes outside the Jinja blocks
    pattern = re.compile(r"(?<![a-zA-Z0-9_./])" + re.escape(english) + r"(?![a-zA-Z0-9_])")
    return any(pattern.search(part) for part in plain_parts)


def _used_by_the_product(key: str) -> bool:
    return _named(key) or _built(key) or _read_by_its_text(key)


def _kept_for_tests() -> frozenset:
    return frozenset(k for keys in KEPT_FOR_TESTS.values() for k in keys)


def test_every_dashboard_text_is_used():
    kept = _kept_for_tests()
    unused = sorted(k for k in _english() if k not in kept and not _used_by_the_product(k))
    assert not unused, (
        f"{len(unused)} dashboard text(s) that nothing uses: {unused}. Delete them from "
        "dashboard/translations.json (every language) and run "
        "scripts/regenerate_localize.py — or, if the code builds the key, add a line "
        "to BUILT in this test."
    )


def test_the_two_lists_hold_nothing_dead():
    english = _english()
    sources = _sources()
    dead = []
    for pattern, piece, where in BUILT:
        if piece not in sources:
            dead.append(f"BUILT {pattern}: the piece {piece} is gone from {where}")
        elif not any(re.fullmatch(pattern, k) for k in english):
            dead.append(f"BUILT {pattern}: no key matches it")
    for test_file, keys in KEPT_FOR_TESTS.items():
        path = ROOT / test_file
        asked = frozenset(_NAME.findall(_read(path))) if path.is_file() else frozenset()
        for key in keys:
            if key not in english:
                dead.append(f"KEPT_FOR_TESTS {key}: not in translations.json")
            elif key not in asked:
                dead.append(f"KEPT_FOR_TESTS {key}: {test_file} no longer asks for it")
            elif _used_by_the_product(key):
                dead.append(f"KEPT_FOR_TESTS {key}: the product uses it now")
    assert not dead, "Remove these lines from this test:\n" + "\n".join(dead)
