"""(#1522) 21 sensors nothing in SEM read are gone, with the code only they used.

"Home Assistant measures, SEM decides": SEM counts a number when one of its
decisions needs it or one of its own screens shows it. These 21 had no
reader in SEM: no card, no screen, no decision, no service, no user doc.

Pinned here:

* none of the 21 keys is an entity description, has a name in
  ``strings.json`` or a language file, or an icon;
* an install that had them loses their rows in the entity registry at
  setup (the entity sweep of #1428), and nothing else is touched;
* a store written by an older version, with the removed fields in it,
  loads;
* each computation that STAYED, with the reader it stayed for.
"""
from __future__ import annotations

import ast
import json
import re
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from freezegun import freeze_time

from custom_components.solar_energy_management import going_away
from custom_components.solar_energy_management.const import DOMAIN
from custom_components.solar_energy_management.coordinator.coordinator import (
    SEMCoordinator,
)
from custom_components.solar_energy_management.coordinator.energy_calculator import (
    EnergyCalculator,
)
from custom_components.solar_energy_management.coordinator.storage import (
    CALCULATOR_STATE_KEYS,
    SEMStorage,
)
from custom_components.solar_energy_management.coordinator.types import (
    BatterySessionData,
    CostData,
    EnergyTotals,
    PowerReadings,
    SEMData,
)

from .ast_contracts import call_sites, symbol_reference_files
from .test_1522_going_away_notice import _description_keys

ROOT = Path(__file__).resolve().parents[1]

MONEY = (
    "daily_grid_export_negative_kwh", "daily_grid_export_negative_cost",
    "daily_battery_grid_cost", "battery_stored_grid_share",
    "daily_self_consumption_value", "yearly_self_consumption_value",
    "daily_export_value", "yearly_export_value",
    "daily_feed_in_fees", "yearly_feed_in_fees",
    "daily_net_cost", "monthly_net_cost", "yearly_net_cost",
    "lifetime_grid_cost", "roi_annual_savings",
)
BATTERY_SESSION = (
    "battery_session_type", "battery_session_energy",
    "battery_session_solar_share", "battery_session_cost",
    "battery_session_savings", "battery_session_duration",
)
REMOVED = MONEY + BATTERY_SESSION


def _word(key: str) -> re.Pattern:
    return re.compile(r"(?<![A-Za-z0-9_])" + re.escape(key) + r"(?![A-Za-z0-9_])")


# ── gone from the code and the texts ────────────────────────────────────────

def test_the_list_is_the_21():
    assert len(REMOVED) == len(set(REMOVED)) == 21


def test_none_is_an_entity_description():
    from custom_components.solar_energy_management.binary_sensor import (
        BINARY_SENSOR_TYPES,
    )
    from custom_components.solar_energy_management.sensor import SENSOR_TYPES

    source = _description_keys("sensor.py", "SENSOR_TYPES")
    built = {d.key for d in SENSOR_TYPES} | {d.key for d in BINARY_SENSOR_TYPES}
    # the scan sees the table: sensors that stay are in it
    assert {"battery_soc", "daily_savings", "battery_session_avg_power"} <= source
    assert len(built) > 200
    assert not set(REMOVED) & (source | built)


def test_none_has_a_name_or_an_icon():
    files = [ROOT / "strings.json", ROOT / "icons.json",
             *sorted((ROOT / "translations").glob("*.json"))]
    assert len(files) == 18
    for path in files:
        text = path.read_text(encoding="utf-8")
        sensors = json.loads(text)["entity"]["sensor"]
        # the file is read: a sensor that stays is in it
        assert "daily_savings" in sensors, path.name
        named = [key for key in REMOVED if key in sensors or _word(key).search(text)]
        assert not named, f"{path.name} still names {named}"


def test_the_going_away_table_names_none():
    """They are not going any more: they are gone."""
    assert not set(REMOVED) & {item.key for item in going_away.GOING_AWAY}
    assert going_away.of_kind(going_away.KIND_SENSOR) == ()


def test_no_label_module_or_counter_list_names_one():
    from custom_components.solar_energy_management.consts.labels import (
        SENSOR_LABEL_MAPPING,
    )
    from custom_components.solar_energy_management.coordinator.install_modules import (
        CORE_BY_DECISION, ENTITY_MODULES,
    )
    from custom_components.solar_energy_management.sensor import (
        NO_RESET_TOTAL_KEYS, SESSION_SENSOR_STARTS,
    )
    from custom_components.solar_energy_management.utils.never_back import (
        MAY_FALL, NEVER_BACK_KEYS,
    )
    named = (set(SENSOR_LABEL_MAPPING) | {key for _p, key in ENTITY_MODULES}
             | {key for _p, key in CORE_BY_DECISION} | set(NO_RESET_TOTAL_KEYS)
             | set(SESSION_SENSOR_STARTS) | set(MAY_FALL) | set(NEVER_BACK_KEYS))
    assert len(named) > 150
    assert not set(REMOVED) & named


def test_the_troubleshooting_page_lists_every_removed_sensor():
    """So a user can look up a sensor that is gone from an automation."""
    text = (ROOT / "docs" / "TROUBLESHOOTING.md").read_text(encoding="utf-8")
    start = text.index("### SEM tells you before it removes something you use")
    section = text[start:text.index("\n## ", start + 5)]
    assert not [key for key in REMOVED if f"`sensor.sem_{key}`" not in section]


# ── the entity registry of an install that had them ─────────────────────────

@pytest.mark.asyncio
async def test_setup_removes_the_old_registry_rows_and_nothing_else(sem_real_hass):
    """An install updated from a version that had the 21 sensors: their
    rows leave the entity registry at setup, in both unique id forms SEM
    has used, a renamed one and a switched-off one too. A row of another
    integration with the same unique id and a SEM sensor that still exists
    stay."""
    from homeassistant.helpers import entity_registry as er

    from custom_components.solar_energy_management.tests.ha_plugin import (
        MockConfigEntry,
    )

    from .test_1144_saved_site_limit import _unload
    from .test_1154_removed_first_charger_flat_keys import FIRST, _entry

    hass = sem_real_hass
    entry = _entry(hass, [FIRST])
    entry.add_to_hass(hass)
    other_entry = MockConfigEntry(domain="other", data={})
    other_entry.add_to_hass(hass)
    registry = er.async_get(hass)

    old = {}
    for n, key in enumerate(REMOVED):
        head = f"{entry.entry_id}_" if n % 2 else "sem_"
        old[key] = registry.async_get_or_create(
            "sensor", DOMAIN, head + key, config_entry=entry,
            suggested_object_id=f"sem_{key}").entity_id
    # one the user renamed and one the user switched off: both go too
    registry.async_update_entity(old["daily_net_cost"],
                                 new_entity_id="sensor.what_today_cost")
    old["daily_net_cost"] = "sensor.what_today_cost"
    registry.async_update_entity(
        old["battery_session_type"], disabled_by=er.RegistryEntryDisabler.USER)
    theirs = registry.async_get_or_create(
        "sensor", "other", "sem_daily_net_cost", config_entry=other_entry,
        suggested_object_id="their_daily_net_cost")
    kept = registry.async_get_or_create(
        "sensor", DOMAIN, "sem_daily_savings", config_entry=entry,
        suggested_object_id="sem_daily_savings")
    assert len(old) == 21 and all(registry.async_get(e) for e in old.values())

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    try:
        left = [key for key, entity_id in old.items() if registry.async_get(entity_id)]
        assert not left, f"still in the registry: {left}"
        ours = er.async_entries_for_config_entry(registry, entry.entry_id)
        assert len(ours) > 100
        tails = {r.unique_id.removeprefix(f"{entry.entry_id}_").removeprefix("sem_")
                 for r in ours if r.domain == "sensor"}
        assert not set(REMOVED) & tails
        # another integration's row, same unique id: untouched
        assert registry.async_get(theirs.entity_id).id == theirs.id
        # a SEM sensor that still exists keeps its row (same registry id)
        assert registry.async_get(kept.entity_id).id == kept.id
        assert hass.states.get(kept.entity_id) is not None
        # the one battery session sensor that stays is there
        assert "battery_session_avg_power" in tails
    finally:
        await _unload(hass, entry)


# ── a store written by an older version ─────────────────────────────────────

TODAY = date(2026, 12, 22)
MONTH = "2026_12"
YEAR = "2026"

#: what a 2.4 daily store held for the removed sensors, beside rows that stay
OLD_DAILY_STORE = {
    "daily_accumulators": {
        f"solar_{TODAY}": 12.5, f"grid_export_{TODAY}": 4.0,
        f"grid_export_negative_{TODAY}": 1.5},
    "monthly_accumulators": {
        f"grid_export_{MONTH}": 80.0, f"grid_export_negative_{MONTH}": 6.0},
    "yearly_accumulators": {
        f"grid_export_{YEAR}": 1500.0, f"grid_export_negative_{YEAR}": 9.0},
    "lifetime_accumulators": {
        "lifetime_grid_export": 9000.0, "lifetime_grid_export_negative": 9.0},
    "daily_cost_accumulators": {
        f"cost_import_{TODAY}": 2.0, f"cost_export_{TODAY}": 0.5,
        f"cost_export_negative_{TODAY}": 0.07,
        f"cost_batt_charge_grid_{TODAY}": 0.33,
        f"value_self_consumption_{TODAY}": 1.1, f"value_export_{TODAY}": 0.6,
        f"value_feed_in_fee_{TODAY}": 0.1},
    "monthly_cost_accumulators": {
        f"cost_import_{MONTH}": 40.0, f"cost_export_negative_{MONTH}": 0.3,
        f"cost_batt_charge_grid_{MONTH}": 4.0, f"value_export_{MONTH}": 9.0},
    "yearly_cost_accumulators": {
        f"cost_import_{YEAR}": 400.0, f"cost_export_negative_{YEAR}": 0.4,
        f"value_self_consumption_{YEAR}": 300.0, f"value_export_{YEAR}": 90.0,
        f"value_feed_in_fee_{YEAR}": 12.0},
    "accumulated_savings": 1234.5,
    "accumulated_battery_savings": 55.0,
    "accumulated_cost": 987.6,                 # fed lifetime_grid_cost
    "accumulated_export_revenue": 321.0,
    "accumulated_grid_import_kwh": 4321.0,     # fed lifetime_grid_cost
    "accumulated_self_consumed_kwh": 6000.0,
    "accumulated_export_kwh": 4000.0,
    "battery_provenance": {"pools": {"fleet": {
        "solar_kwh": 3.0, "grid_kwh": 1.0, "grid_cost": 0.11, "unknown_kwh": 0.5}}},
    "battery_session": {
        "active": False, "session_type": "charge",
        "start_time": "2026-12-22T10:00:00+01:00",
        "duration_minutes": 30.0, "energy_kwh": 1.5, "avg_power_w": 3000.0,
        # the fields of the removed sensors
        "solar_energy_kwh": 1.2, "grid_energy_kwh": 0.3, "solar_share_pct": 80.0,
        "cost": 0.09, "savings": 0.0, "saved_at": "2026-12-22T10:30:00+00:00"},
}


async def _loaded_old_store() -> SEMStorage:
    """The real store, loading what the older version wrote (as JSON)."""
    hass = MagicMock()
    hass.data = {}
    energy_store, daily_store = MagicMock(), MagicMock()
    energy_store.async_load = AsyncMock(return_value=None)
    daily_store.async_load = AsyncMock(
        return_value=json.loads(json.dumps(OLD_DAILY_STORE)))
    with patch("custom_components.solar_energy_management.coordinator.storage.Store",
               side_effect=[energy_store, daily_store]):
        store = SEMStorage(hass, "old_entry")
    await store.async_load()
    return store


@pytest.mark.asyncio
async def test_an_old_store_with_the_removed_fields_loads():
    store = await _loaded_old_store()
    assert store.is_loaded
    state = store.export_energy_calculator_state()
    # the two totals of the lifetime grid cost are no calculator state now
    assert not {"accumulated_cost", "accumulated_grid_import_kwh"} & set(state)
    assert not {"accumulated_cost", "accumulated_grid_import_kwh"} \
        & set(CALCULATOR_STATE_KEYS)

    calc = EnergyCalculator({"update_interval": 30}, MagicMock())
    calc.restore_state(state)
    # what stays came back
    assert calc._accumulated_savings == 1234.5
    assert calc._accumulated_export_kwh == 4000.0
    assert calc._get_daily("solar", TODAY) == 12.5
    assert calc._get_daily_cost("cost_import", TODAY) == 2.0
    assert calc._battery_provenance.fleet_grid_fraction() == pytest.approx(1.0 / 4.5)
    # and the calculator does not write the removed fields back
    saved = calc.get_state()
    assert not {"accumulated_cost", "accumulated_grid_import_kwh"} & set(saved)
    with freeze_time("2026-12-22 12:00:00"):
        costs = calc.calculate_costs(EnergyTotals())
    assert costs.daily_costs == 2.0
    assert costs.daily_net_cost == 1.5


@pytest.mark.asyncio
async def test_an_old_store_loses_the_keys_nothing_reads():
    """The file an older version wrote loads, and what nothing reads is
    not kept in the store: the next save leaves it out."""
    store = await _loaded_old_store()
    assert store.is_loaded
    kept = store._daily_data
    assert not {"accumulated_cost", "accumulated_grid_import_kwh"} & set(kept)
    assert kept["lifetime_accumulators"] == {"lifetime_grid_export": 9000.0}
    # what is read stays
    assert kept["accumulated_savings"] == 1234.5
    assert kept["accumulated_export_kwh"] == 4000.0
    assert kept["daily_accumulators"][f"solar_{TODAY}"] == 12.5
    # and no code names the three any more
    for path in sorted(ROOT.rglob("*.py")):
        rel = path.relative_to(ROOT).as_posix()
        if rel.startswith(("tests/", "graphify-out/")) or "node_modules" in rel:
            continue
        text = path.read_text(encoding="utf-8")
        if rel != "coordinator/storage.py":
            for name in ("accumulated_cost", "accumulated_grid_import_kwh",
                         "lifetime_grid_export_negative"):
                assert name not in text, (rel, name)


@pytest.mark.asyncio
async def test_the_old_rows_of_a_removed_counter_go_with_their_day():
    """Nothing writes the removed rows any more. The day's and the month's
    go at the next rollover, as every old row does."""
    store = await _loaded_old_store()
    calc = EnergyCalculator({"update_interval": 30}, MagicMock())
    calc.restore_state(store.export_energy_calculator_state())
    assert f"cost_export_negative_{TODAY}" in calc._daily_cost_accumulators

    tomorrow = TODAY + timedelta(days=31)
    calc._check_rollover(tomorrow, calc._month_key(tomorrow), str(tomorrow.year))
    gone = ("grid_export_negative", "cost_export_negative", "cost_batt_charge_grid",
            "value_self_consumption", "value_export", "value_feed_in_fee")
    for rows in (calc._daily_accumulators, calc._monthly_accumulators,
                 calc._yearly_accumulators, calc._daily_cost_accumulators,
                 calc._monthly_cost_accumulators, calc._yearly_cost_accumulators):
        assert not [k for k in rows if k.startswith(gone)], rows


@pytest.mark.asyncio
async def test_an_old_battery_session_record_is_restored_without_its_old_fields():
    store = await _loaded_old_store()
    coord = SEMCoordinator.__new__(SEMCoordinator)
    coord._storage = store
    coord._battery_session = BatterySessionData()
    coord._restore_battery_session_state()
    assert coord._battery_session == BatterySessionData(
        active=False, session_type="charge",
        start_time="2026-12-22T10:00:00+01:00", duration_minutes=30.0,
        energy_kwh=1.5, avg_power_w=3000.0)
    # the next save drops the old fields from the record
    coord._save_battery_session_state()
    assert set(store.get_battery_session_state()) == {
        "active", "session_type", "start_time", "saved_at",
        "duration_minutes", "energy_kwh", "avg_power_w"}


# ── what stayed, and who reads it ───────────────────────────────────────────

def _key_reads(path: str, key: str) -> list:
    """The lines of ``path`` that read ``key`` from a mapping: ``x.get(key)``
    or ``x[key]``. Read from the code tree, so a comment is no reader."""
    tree = ast.parse((ROOT / path).read_text(encoding="utf-8"))
    lines = []
    for node in ast.walk(tree):
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                and node.func.attr == "get" and node.args
                and isinstance(node.args[0], ast.Constant)
                and node.args[0].value == key):
            lines.append(node.lineno)
        elif (isinstance(node, ast.Subscript) and isinstance(node.slice, ast.Constant)
              and node.slice.value == key and isinstance(node.ctx, ast.Load)):
            lines.append(node.lineno)
    return lines


def _files(hits) -> set:
    return {hit[0] for hit in hits}


def _sensor_keys() -> set:
    from custom_components.solar_energy_management.sensor import SENSOR_TYPES
    return {d.key for d in SENSOR_TYPES}


def test_the_days_net_cost_stays_for_the_summary_the_assistant_and_diagnostics():
    """``daily_net_cost`` lost its sensor only. Its readers:
    ``coordinator/coordinator.py`` hands ``costs.daily_net_cost`` to the
    evening summary (``notify_daily_summary``) and to the energy assistant
    (``daily_cost=``); ``coordinator/notifications.py`` prints it;
    ``diagnostics.py`` puts it in ``costs_daily``."""
    calc = EnergyCalculator({"update_interval": 30}, MagicMock())
    calc._daily_cost_accumulators = {
        f"cost_import_{TODAY}": 3.0, f"cost_export_{TODAY}": 0.75}
    with freeze_time("2026-12-22 12:00:00"):
        costs = calc.calculate_costs(EnergyTotals())
    assert costs.daily_net_cost == 2.25
    assert SEMData(costs=costs).to_dict()["daily_net_cost"] == 2.25
    # it is the only one of the 21 keys the data still holds
    assert set(REMOVED) & set(SEMData().to_dict()) == {"daily_net_cost"}
    assert set(REMOVED) & set(CostData.__dataclass_fields__) == {"daily_net_cost"}

    # the three readers, found in the code tree
    assert "coordinator/coordinator.py" in _files(
        symbol_reference_files("daily_net_cost"))
    assert _key_reads("coordinator/notifications.py", "daily_net_cost")
    assert _key_reads("diagnostics.py", "daily_net_cost")


def test_the_savings_per_year_stay_inside_the_payback_estimate():
    """``roi_annual_savings`` was a sensor and a step of
    ``roi_payback_years`` (a sensor that stays, ``sensor.py``): the step
    stays inside ``EnergyCalculator.calculate_costs``."""
    calc = EnergyCalculator(
        {"electricity_import_rate": 0.30, "electricity_export_rate": 0.08,
         "system_investment_cost": 10000}, MagicMock())
    calc._accumulated_savings = 2000.0
    with freeze_time("2026-12-22 12:00:00"):
        calc._install_year_decimal = 2025.0        # two years old
        costs = calc.calculate_costs(EnergyTotals())
    # 2000 saved in 2 years = 1000 a year; 8000 left = 8 more years
    assert costs.roi_payback_years == pytest.approx(10.0)
    assert not hasattr(costs, "roi_annual_savings")
    assert "roi_payback_years" in _sensor_keys()


def test_the_years_export_stays_for_the_feed_in_fee_tier():
    """The removed ``yearly_export_value`` was money. The year's exported
    kWh are another number and a decision input: ``coordinator.py`` gives
    ``export_year_to_date_kwh()`` to the tariff provider each cycle
    (``export_ytd_kwh``), which picks the fee tier with it."""
    from custom_components.solar_energy_management.tariff import value_layer as vl
    from custom_components.solar_energy_management.tariff.value_layer import (
        settings_from_config,
    )
    calc = EnergyCalculator({"update_interval": 30}, MagicMock())
    calc._yearly_accumulators[f"grid_export_{YEAR}"] = 1500.0
    with freeze_time("2026-12-22 12:00:00"):
        ytd = calc.export_year_to_date_kwh()
    assert ytd == 1500.0
    tiers = settings_from_config({
        vl.CONF_FEED_IN_FEE_MODEL: vl.FEE_TIERED,
        vl.CONF_FEED_IN_FEE_TIERS: "0:0, 1000:0.02"})
    assert tiers.fee_rate(ytd) == 0.02
    assert "coordinator/coordinator.py" in _files(
        call_sites("export_year_to_date_kwh"))
    assert {"coordinator/coordinator.py", "tariff/tariff_provider.py"} <= _files(
        symbol_reference_files("export_ytd_kwh"))


def test_the_fee_position_stays_for_the_diagnose_action():
    """The three figures the removed fees sensor showed as attributes are
    still in the data: the ``diagnose`` action's tariff section lists them
    (``_DIAGNOSE_TARIFF_STATE`` in ``__init__.py``)."""
    keys = {"tariff_export_ytd_kwh", "tariff_feed_in_fee_rate",
            "tariff_next_fee_tier_kwh"}
    assert keys <= set(SEMData().to_dict())
    tree = ast.parse((ROOT / "__init__.py").read_text(encoding="utf-8"))
    listed = [
        {c.value for c in ast.walk(node.value) if isinstance(c, ast.Constant)}
        for node in ast.walk(tree) if isinstance(node, ast.Assign)
        and getattr(node.targets[0], "id", None) == "_DIAGNOSE_TARIFF_STATE"]
    assert len(listed) == 1 and keys <= listed[0]


def test_the_value_fields_still_reach_the_tariff_provider():
    """The install module that made the six value sensors appear is gone
    with them. The value fields are a decision input and stay: the
    coordinator gives them to the tariff provider when it is built and on
    every options refresh (``value_settings_from_config`` in
    ``coordinator/coordinator.py``), and the export price SEM decides on
    has the fee taken off."""
    from custom_components.solar_energy_management.coordinator.install_modules import (
        Module,
    )
    from custom_components.solar_energy_management.tariff import value_layer as vl
    from custom_components.solar_energy_management.tariff.tariff_provider import (
        StaticTariffProvider,
    )
    assert "value_tariff" not in {m.value for m in Module}
    pushes = [hit for hit in call_sites("value_settings_from_config")
              if hit[0] == "coordinator/coordinator.py"]
    assert len(pushes) >= 2
    provider = StaticTariffProvider(peak_rate=0.40, off_peak_rate=0.40, export_rate=0.08)
    provider.value_settings = vl.ValueSettings(fee_model=vl.FEE_PER_KWH, fee=0.03)
    assert provider.get_tariff_data().current_export_rate == pytest.approx(0.05)


def test_the_battery_pool_stays_for_savings_autarky_and_the_cars_price():
    """``battery_stored_grid_share`` and ``daily_battery_grid_cost`` are
    gone; the pool they read (``coordinator/battery_provenance.py``) stays.
    Its readers in ``coordinator/energy_calculator.py``: the battery
    savings (``discharge_fleet``, ``implied_savings_rate``), autarky
    (``fleet_grid_fraction``) and what a battery kWh costs the car
    (``ev_battery_cost_rate`` → ``implied_cost_rate``)."""
    calc = EnergyCalculator({"update_interval": 30}, MagicMock())
    calc._battery_provenance.charge("fleet", 3.0, 1.0, 0.30)
    assert calc._battery_provenance.fleet_grid_fraction() == pytest.approx(0.25)
    assert calc._battery_provenance.implied_savings_rate(0.30) == pytest.approx(0.225)
    assert calc.ev_battery_cost_rate() == pytest.approx(0.075)
    assert not hasattr(calc._battery_provenance, "fleet_grid_share_measured")
    for reader in ("discharge_fleet", "implied_savings_rate",
                   "fleet_grid_fraction", "implied_cost_rate"):
        assert "coordinator/energy_calculator.py" in _files(call_sites(reader)), reader
    # the car's price is asked for outside the calculator
    assert _files(call_sites("ev_battery_cost_rate")) - {
        "coordinator/energy_calculator.py"}


def test_the_charge_split_stays_for_its_two_sensors():
    """The day's grid charge cost is gone; the split of the charge by
    origin stays for ``daily_battery_charge_solar`` and
    ``daily_battery_charge_grid`` (sensors that stay, ``sensor.py``)."""
    calc = EnergyCalculator({"update_interval": 30}, MagicMock())
    calc.accumulate_battery_charge_split(2.0, 1.0, TODAY)
    split = calc.get_battery_charge_split(TODAY)
    assert (split["solar_today_kwh"], split["grid_today_kwh"]) == (2.0, 1.0)
    assert "grid_cost_today" not in split
    assert {"daily_battery_charge_solar", "daily_battery_charge_grid"} <= _sensor_keys()
    assert not [k for k in calc._daily_cost_accumulators
                if k.startswith("cost_batt_charge_grid")]


def test_the_battery_session_stays_for_its_average_power():
    """Six battery session sensors are gone. The session itself stays:
    ``battery_session_avg_power`` (``sensor.py``) is its energy over its
    duration (``BatteryCycleMixin._update_battery_session_tracking``)."""
    from datetime import datetime, timezone

    coord = SEMCoordinator.__new__(SEMCoordinator)
    coord.update_interval = timedelta(seconds=10)
    coord._battery_session = BatterySessionData()
    coord._battery_session_idle_count = 0
    coord._battery_session_opposite_count = 0
    power = PowerReadings(battery_charge_power=3000.0, battery_discharge_power=0.0)
    t0 = datetime(2026, 12, 22, 11, 0, tzinfo=timezone.utc)
    for n in range(6):
        with freeze_time(t0 + timedelta(seconds=10 * n)):
            coord._update_battery_session_tracking(power)
    session = coord._battery_session
    assert session.active and session.session_type == "charge"
    assert session.avg_power_w == pytest.approx(3000.0, rel=0.01)
    assert set(BatterySessionData.__dataclass_fields__) == {
        "active", "session_type", "start_time", "duration_minutes",
        "energy_kwh", "avg_power_w"}
    data = SEMData(battery_session=session).to_dict()
    assert {k for k in data if k.startswith("battery_session")} == {
        "battery_session_avg_power"}
    assert data["battery_session_avg_power"] == 3000
    assert "battery_session_avg_power" in _sensor_keys()
