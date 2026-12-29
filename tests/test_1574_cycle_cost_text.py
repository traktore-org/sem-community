"""(#1574) What a user reads about the cycle cost is what SEM does.

The options reference said the setting is the cost of a full cycle and that
SEM counts half of it each way. SEM counts the setting TWICE for a stored
kWh (one way in, one way out), so a user who followed the docs set double.
The row in the GUI had no help. Every text now says "twice" with the sum.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from custom_components.solar_energy_management.coordinator.battery_charge_scheduler import (
    SchedulerConfig,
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


@pytest.mark.parametrize("lang", sorted(TRANSLATIONS))
def test_every_language_has_the_help_with_the_sum(lang: str):
    text = TRANSLATIONS[lang].get(HELP_KEY)
    assert text, f"{lang} has no {HELP_KEY}"
    assert "÷" in text and "× 2 ×" in text
    assert "SEM" in text
    if lang != "en":
        assert text != TRANSLATIONS["en"][HELP_KEY]
