"""(#1574) What a user reads about the cycle cost is what SEM does.

The options reference said the setting is the cost of a full cycle and that
SEM counts half of it each way. SEM counts the setting TWICE for a stored
kWh (one way in, one way out), so a user who followed the docs set double.
The row in the GUI and the field in Home Assistant's form had no help. Both
now say "twice" with the sum, and two tests hold the factor to the code.
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from custom_components.solar_energy_management.coordinator.battery_charge_scheduler import (
    BatteryChargeScheduler,
    SchedulerConfig,
    SchedulerState,
)

ROOT = Path(__file__).resolve().parent.parent
HELP_KEY = "config_help_bs_cycle_cost"
TRANSLATIONS = json.loads((ROOT / "dashboard" / "translations.json").read_text("utf-8"))


def _reference_row() -> str:
    rows = [line for line in (ROOT / "docs" / "OPTIONS_REFERENCE.md").read_text("utf-8").splitlines()
            if line.startswith("| `battery_cycle_cost` |")]
    assert len(rows) == 1
    return rows[0]


def test_the_fact_the_texts_state():
    """A stored kWh costs twice the setting, and the sum in the help gives the
    setting: 8000 for 10 kWh and 6000 cycles is 0.067 each way."""
    assert SchedulerConfig.from_config({"battery_cycle_cost": 0.03}).wear_per_kwh == pytest.approx(0.06)
    setting = 8000 / (10 * 2 * 6000)
    assert round(setting, 3) == 0.067
    # both ways together are the price of one cycle of one kWh
    assert SchedulerConfig.from_config({"battery_cycle_cost": setting}).wear_per_kwh == pytest.approx(8000 / (10 * 6000))


def test_the_options_reference_says_twice_not_half():
    row = _reference_row()
    assert "twice" in row
    assert "half" not in row
    assert "× 2 ×" in row


def test_the_sale_check_names_wear_as_twice_the_setting():
    text = (ROOT / "docs" / "BATTERY_EXPORT_ARBITRAGE.md").read_text("utf-8")
    assert "efficiency + wear`" in text
    assert "Wear is twice the cycle cost" in text
    assert "per kWh, each way" in text


def test_the_row_has_the_help():
    src = (ROOT / "dashboard" / "card" / "src" / "util" / "next-settings.js").read_text("utf-8")
    block = re.search(r"const ROW_HELP = \{(.*?)\};", src, re.S)
    assert block, "ROW_HELP is gone"
    assert re.search(rf"battery_cycle_cost:\s*'{HELP_KEY}'", block.group(1))


#: the word each language uses for "twice"; a help that says "half" or
#: "once" has none of them
TWICE = {
    "cs": "dvakrát", "da": "to gange", "de": "zweimal", "en": "twice",
    "es": "dos veces", "fi": "kahdesti", "fr": "deux fois", "hu": "kétszer",
    "it": "due volte", "nl": "twee keer", "nb": "to ganger", "pl": "dwa razy",
    "pt": "duas vezes", "ro": "de două ori", "sv": "två gånger", "zh": "两次",
}


@pytest.mark.parametrize("lang", sorted(TRANSLATIONS))
def test_every_language_has_the_help_with_the_sum(lang: str):
    text = TRANSLATIONS[lang].get(HELP_KEY)
    assert text, f"{lang} has no {HELP_KEY}"
    assert "÷" in text and "× 2 ×" in text
    assert "SEM" in text
    assert TWICE[lang] in text, f"{lang} does not say twice"
    if lang != "en":
        assert text != TRANSLATIONS["en"][HELP_KEY]


def test_the_languages_are_all_there():
    assert set(TWICE) == set(TRANSLATIONS)


def _form_texts() -> dict[str, str]:
    """The description under the field in Home Assistant's own form."""
    out = {}
    for path in [ROOT / "strings.json", *sorted((ROOT / "translations").glob("*.json"))]:
        step = json.loads(path.read_text("utf-8"))["options"]["step"]["battery_scheduler"]
        out[path.name] = step.get("data_description", {}).get("battery_cycle_cost", "")
    return out


def test_the_form_says_the_same_as_the_row():
    """The field in Home Assistant's form had only the label "Battery Cycle
    Cost (degradation)". It carries the row's help, language by language."""
    texts = _form_texts()
    assert len(texts) == 17  # strings.json and 16 languages
    for name, text in texts.items():
        lang = {"strings": "en", "zh-Hans": "zh"}.get(name[:-5], name[:-5])
        assert text == TRANSLATIONS[lang][HELP_KEY], name


def _sale(setting: float, export: float, buy_back: float) -> SchedulerState:
    scheduler = BatteryChargeScheduler(MagicMock(), SchedulerConfig(
        arbitrage_enabled=True, arbitrage_min_export_price=0.20,
        arbitrage_reserve_soc=50.0, max_discharge_power_w=4000.0,
        roundtrip_efficiency=0.90, battery_cycle_cost=setting))
    return scheduler.evaluate_arbitrage(80.0, export, buy_back).state


def test_the_sale_check_counts_the_setting_twice():
    """The page says: export price > import ÷ efficiency + wear, and wear is
    twice the cycle cost. 0.18 ÷ 0.9 = 0.20; with a setting of 0.05 the sale
    pays above 0.30, not above 0.25."""
    assert _sale(0.05, 0.31, 0.18) is SchedulerState.DISCHARGING_ARBITRAGE
    assert _sale(0.05, 0.29, 0.18) is not SchedulerState.DISCHARGING_ARBITRAGE
    assert _sale(0.05, 0.26, 0.18) is not SchedulerState.DISCHARGING_ARBITRAGE
    # no wear: the same sale pays from 0.20 on
    assert _sale(0.0, 0.26, 0.18) is SchedulerState.DISCHARGING_ARBITRAGE


def test_a_night_charge_counts_the_setting_twice():
    scheduler = BatteryChargeScheduler(MagicMock(), SchedulerConfig(
        roundtrip_efficiency=0.90, battery_cycle_cost=0.05))
    assert scheduler.charge_cost(0.18) == pytest.approx(0.18 / 0.90 + 2 * 0.05)
