"""(#1527) 28 sensors that only repeated Home Assistant's numbers are gone.

The screens read kWh, money, flows and CO2 from Home Assistant (the card's
``util/ha-energy.js``). What only fed those rows left with them.

Pinned here: no code, text, icon or card names one of the 28; an install
that had them loses their rows at setup; an older store loads; and each
sensor or computation that STAYED, with the reader it stayed for.
"""
from __future__ import annotations

import json
import re
from datetime import date
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from freezegun import freeze_time

from custom_components.solar_energy_management.const import DOMAIN
from custom_components.solar_energy_management.coordinator.energy_calculator import (
    _DAILY_COST_STAT_KEYS,
    _MONTHLY_COST_STAT_KEYS,
    _MONTHLY_ENERGY_STAT_KEYS,
    _YEARLY_ENERGY_STAT_KEYS,
    EnergyCalculator,
)
from custom_components.solar_energy_management.coordinator.types import (
    CostData,
    EnergyTotals,
    SEMData,
)

ROOT = Path(__file__).resolve().parents[1]
TODAY = date(2026, 12, 22)

REMOVED = (
    "monthly_solar_yield_energy", "monthly_grid_import_energy",
    "monthly_battery_charge_energy", "monthly_battery_discharge_energy",
    "monthly_home_consumption_energy", "monthly_ev_consumption_energy",
    "yearly_solar_yield_energy", "yearly_grid_import_energy",
    "yearly_battery_charge_energy", "yearly_battery_discharge_energy",
    "yearly_home_consumption_energy", "yearly_ev_energy",
    "flow_solar_to_home_energy", "flow_solar_to_battery_energy",
    "flow_solar_to_grid_energy", "flow_grid_to_home_energy",
    "flow_grid_to_battery_energy", "flow_battery_to_home_energy",
    "daily_costs", "monthly_costs", "yearly_costs",
    "daily_export_revenue", "monthly_export_revenue", "yearly_export_revenue",
    "yearly_co2_avoided", "yearly_trees_equivalent",
    "lifetime_co2_avoided", "lifetime_trees_equivalent",
)
#: still in the coordinator's data: the diagnostics download shows them
DIAGNOSTICS_KEEP = {
    "yearly_solar_yield_energy", "yearly_grid_import_energy",
    "yearly_co2_avoided", "yearly_trees_equivalent",
    "daily_costs", "daily_export_revenue",
}


def _sensor_keys() -> set:
    from custom_components.solar_energy_management.sensor import SENSOR_TYPES
    return {d.key for d in SENSOR_TYPES}


def test_none_is_a_sensor_has_a_name_an_icon_or_a_list_entry():
    from custom_components.solar_energy_management.consts.labels import (
        SENSOR_LABEL_MAPPING,
    )
    from custom_components.solar_energy_management.coordinator.install_modules import (
        ENTITY_MODULES,
    )
    from custom_components.solar_energy_management.utils.never_back import (
        MAY_FALL,
        NEVER_BACK_KEYS,
    )
    gone = set(REMOVED)
    assert len(gone) == len(REMOVED) == 28
    keys = _sensor_keys()
    assert len(keys) > 150 and not gone & keys
    assert not gone & (set(SENSOR_LABEL_MAPPING) | {k for _p, k in ENTITY_MODULES}
                       | set(MAY_FALL) | set(NEVER_BACK_KEYS))
    files = [ROOT / "strings.json", ROOT / "icons.json",
             *sorted((ROOT / "translations").glob("*.json"))]
    assert len(files) == 18
    for path in files:
        named = json.loads(path.read_text(encoding="utf-8"))["entity"]["sensor"]
        assert "daily_savings" in named
        assert not gone & set(named), path.name


def test_no_card_or_template_reads_one():
    """The optional sankey names flows for states it makes itself, by pieces
    (``flow_${src}_to_${sink}``), never as a whole id."""
    word = re.compile(r"sem_(" + "|".join(REMOVED) + r")\b")
    sources = [*(ROOT / "dashboard" / "card" / "src").rglob("*.js"),
               ROOT / "dashboard" / "sem_next_template.yaml"]
    assert len(sources) > 50
    assert not [(p.name, m.group(0)) for p in sources
                for m in [word.search(p.read_text(encoding="utf-8"))] if m]


def test_the_data_keeps_only_what_the_diagnostics_show():
    assert set(REMOVED) & set(SEMData().to_dict()) == DIAGNOSTICS_KEEP
    text = (ROOT / "diagnostics.py").read_text(encoding="utf-8")
    assert all(f'data.get("{key}")' in text for key in DIAGNOSTICS_KEEP)


def test_the_troubleshooting_page_lists_every_one_with_what_to_use():
    text = (ROOT / "docs" / "TROUBLESHOOTING.md").read_text(encoding="utf-8")
    for key in REMOVED:
        row = next((line for line in text.splitlines()
                    if f"`sensor.sem_{key}`" in line), "")
        assert row.count("|") == 4 and row.split("|")[3].strip(), key


@pytest.mark.asyncio
async def test_setup_removes_their_registry_rows(sem_real_hass):
    from homeassistant.helpers import entity_registry as er

    from .test_1144_saved_site_limit import _unload
    from .test_1154_removed_first_charger_flat_keys import FIRST, _entry

    hass = sem_real_hass
    entry = _entry(hass, [FIRST])
    entry.add_to_hass(hass)
    registry = er.async_get(hass)
    old = [registry.async_get_or_create(
        "sensor", DOMAIN, (f"{entry.entry_id}_" if n % 2 else "sem_") + key,
        config_entry=entry, suggested_object_id=f"sem_{key}").entity_id
        for n, key in enumerate(REMOVED)]
    kept = registry.async_get_or_create(
        "sensor", DOMAIN, "sem_yearly_grid_export_energy", config_entry=entry,
        suggested_object_id="sem_yearly_grid_export_energy")
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    try:
        assert not [e for e in old if registry.async_get(e)]
        assert registry.async_get(kept.entity_id).id == kept.id
    finally:
        await _unload(hass, entry)


def test_an_older_state_with_the_removed_rows_loads():
    calc = EnergyCalculator({"update_interval": 30}, MagicMock())
    calc.restore_state({
        "daily_accumulators": {f"solar_{TODAY}": 12.5},
        "daily_cost_accumulators": {
            f"cost_import_{TODAY}": 2.0, f"cost_export_{TODAY}": 0.5,
            f"price_hours_{TODAY}": 11.0, f"price_x_hours_{TODAY}": 3.1},
        "yearly_cost_accumulators": {"cost_import_2026": 400.0},
        "lifetime_accumulators": {"lifetime_co2_live_correction": -1.0},
    })
    with freeze_time("2026-12-22 12:00:00"):
        costs = calc.calculate_costs(EnergyTotals())
    assert costs.daily_net_cost == 1.5
    assert not {"yearly_costs", "lifetime_co2_avoided_kg",
                "price_comparison"} & set(CostData.__dataclass_fields__)


# ── what stayed, and who reads it ───────────────────────────────────────────

def test_what_the_recorder_reads_back_stays_a_sensor():
    """SEM reads its own sensors' statistics: the year's export (the feed-in
    fee step) and the savings (the voice answer) are checked against their
    months; the replay and the day tags read the day rows; the sale history
    reads the pack's export."""
    from custom_components.solar_energy_management.coordinator.day_tag_store import (
        __file__ as day_tags,
    )
    read = {*_MONTHLY_ENERGY_STAT_KEYS.values(), *_YEARLY_ENERGY_STAT_KEYS,
            *_MONTHLY_COST_STAT_KEYS.values(), *_DAILY_COST_STAT_KEYS.values()}
    assert read == {"monthly_grid_export_energy", "yearly_grid_export_energy",
                    "monthly_savings", "monthly_battery_savings",
                    "daily_savings", "daily_battery_savings"}
    text = Path(day_tags).read_text(encoding="utf-8")
    day = {"daily_solar_energy", "daily_home_energy", "daily_grid_import_energy",
           "daily_grid_export_energy", "daily_battery_charge_energy",
           "daily_battery_discharge_energy", "lifetime_solar_yield_energy"}
    assert all(key in text for key in day)
    assert read | day | {"flow_battery_to_grid_energy"} <= _sensor_keys()


def test_what_only_sem_knows_stays_a_sensor():
    """The car by source, its sessions and lifetime, payback: the cards read
    them. The daily CO2 sensor carries the kg per kWh. The user guide names
    both shares, the total with the car and the charge by origin."""
    assert {"flow_solar_to_ev_energy", "flow_battery_to_ev_energy",
            "flow_grid_to_ev_energy", "daily_ev_energy", "lifetime_ev_energy",
            "lifetime_ev_cost", "lifetime_total_savings", "roi_payback_years",
            "daily_co2_avoided", "self_consumption_rate", "autarky_rate",
            "daily_total_consumption", "daily_battery_charge_solar",
            "daily_battery_charge_grid"} <= _sensor_keys()
