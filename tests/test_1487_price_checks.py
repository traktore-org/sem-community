"""(#1487) Two Repairs that say why SEM's money and HA's Energy Dashboard
are apart: SEM cannot read the price it was told to read, or both hold a
typed price and the two are not the same number.

Nothing is said when the dashboard has no price (it shows no money, so
there is nothing to compare), when either side follows a sensor, or when
SEM's price changes over the day."""
from __future__ import annotations

from unittest.mock import MagicMock

import pytest
from homeassistant.helpers import issue_registry as ir

from custom_components.solar_energy_management.const import DOMAIN
from custom_components.solar_energy_management.coordinator.price_checks import (
    PRICE_DARK_REPAIR_S,
    PriceChecks,
    dashboard_fixed_price,
    prices_differ,
    sem_fixed_price,
)
from custom_components.solar_energy_management.ha_energy_reader import (
    EnergyDashboardConfig,
    _extract_grid_config,
)
from custom_components.solar_energy_management.tariff.tariff_provider import (
    DynamicTariffProvider,
    StaticTariffProvider,
)

IMPORT_DIFFERS = "energy_dashboard_import_price_differs"
EXPORT_DIFFERS = "energy_dashboard_export_price_differs"


def _ids(hass):
    return {i for (d, i) in ir.async_get(hass).issues if d == DOMAIN}


def _ed(grid: dict) -> EnergyDashboardConfig:
    config = EnergyDashboardConfig()
    _extract_grid_config(dict({"type": "grid"}, **grid), config)
    return config


# PROD before the fix: one grid entry, typed prices 0.36 and 0.06
PROD_GRID = {
    "stat_energy_from": "sensor.meter_in", "stat_energy_to": "sensor.meter_out",
    "stat_cost": None, "stat_compensation": None,
    "entity_energy_price": None, "number_energy_price": 0.36,
    "entity_energy_price_export": None, "number_energy_price_export": 0.06,
}


# ── what the Energy Dashboard counts with ─────────────────────────────────
def test_the_reader_keeps_the_typed_prices():
    prices = _ed(PROD_GRID).grid_prices
    assert dashboard_fixed_price(prices["import"]) == 0.36
    assert dashboard_fixed_price(prices["export"]) == 0.06


def test_the_older_layout_with_flow_lists():
    config = _ed({
        "flow_from": [{"stat_energy_from": "sensor.in", "stat_cost": None,
                       "entity_energy_price": None, "number_energy_price": 0.3}],
        "flow_to": [{"stat_energy_to": "sensor.out", "stat_compensation": None,
                     "entity_energy_price": None, "number_energy_price": 0.08}]})
    assert dashboard_fixed_price(config.grid_prices["import"]) == 0.3
    assert dashboard_fixed_price(config.grid_prices["export"]) == 0.08


@pytest.mark.parametrize("change", [
    {"number_energy_price": None},                      # no price at all
    {"entity_energy_price": "sensor.price"},            # follows a sensor
    {"stat_cost": "sensor.my_cost"},                    # its own cost sensor
])
def test_no_single_typed_price(change):
    prices = _ed(dict(PROD_GRID, **change)).grid_prices
    assert dashboard_fixed_price(prices["import"]) is None


def test_two_meters_with_two_prices_are_not_one_price():
    config = _ed({"flow_from": [
        {"stat_energy_from": "sensor.day", "number_energy_price": 0.30},
        {"stat_energy_from": "sensor.night", "number_energy_price": 0.20}]})
    assert dashboard_fixed_price(config.grid_prices["import"]) is None


def test_no_grid_no_price():
    assert dashboard_fixed_price(None) is None
    assert dashboard_fixed_price([]) is None


# ── what SEM counts with ──────────────────────────────────────────────────
def test_a_flat_tariff_has_one_price_each_way():
    p = StaticTariffProvider(peak_rate=0.36, off_peak_rate=0.36, export_rate=0.075)
    assert sem_fixed_price(p, "import") == 0.36
    assert sem_fixed_price(p, "export") == 0.075


def test_day_and_night_rates_are_not_one_price():
    p = StaticTariffProvider(peak_rate=0.36, off_peak_rate=0.25, export_rate=0.075)
    assert sem_fixed_price(p, "import") is None
    assert sem_fixed_price(p, "export") == 0.075


async def test_a_dynamic_price_is_not_one_price(hass):
    p = DynamicTariffProvider(hass, price_entity="sensor.price", export_rate=0.08)
    assert sem_fixed_price(p, "import") is None
    assert sem_fixed_price(p, "export") == 0.08
    p2 = DynamicTariffProvider(hass, price_entity="sensor.price",
                               feedin_entity="sensor.feedin")
    assert sem_fixed_price(p2, "export") is None


def test_a_fee_taken_off_the_export_price_is_not_a_typed_price():
    p = MagicMock()
    p._feedin_entity = None
    p.export_rate = 0.08
    p.get_current_export_rate.return_value = 0.07
    assert sem_fixed_price(p, "export") is None


def test_rounding_is_not_a_difference():
    assert not prices_differ(0.36, 0.3601)
    assert prices_differ(0.06, 0.075)
    assert prices_differ(0.36, 0.34)


# ── the Repairs ───────────────────────────────────────────────────────────
async def test_prod_the_export_price_differed(hass):
    """0.36 in both, 0.06 against 0.075: one Repair, with both numbers."""
    checks = PriceChecks()
    provider = StaticTariffProvider(peak_rate=0.36, off_peak_rate=0.36,
                                    export_rate=0.075)
    checks.run(hass, provider, _ed(PROD_GRID), currency="CHF", now_mono=0.0)
    assert _ids(hass) == {EXPORT_DIFFERS}
    issue = ir.async_get(hass).async_get_issue(DOMAIN, EXPORT_DIFFERS)
    assert issue.translation_placeholders == {
        "dashboard": "0.06", "sem": "0.075", "currency": "CHF"}
    assert "the-energy-dashboard-uses-another-price" in issue.learn_more_url

    # the price is corrected in HA: the Repair goes away by itself
    checks.run(hass, provider, _ed(dict(PROD_GRID, number_energy_price_export=0.075)),
               currency="CHF", now_mono=10.0)
    assert _ids(hass) == set()


async def test_both_sides_can_differ(hass):
    checks = PriceChecks()
    provider = StaticTariffProvider(peak_rate=0.30, off_peak_rate=0.30,
                                    export_rate=0.075)
    checks.run(hass, provider, _ed(PROD_GRID), currency="CHF", now_mono=0.0)
    assert _ids(hass) == {IMPORT_DIFFERS, EXPORT_DIFFERS}


@pytest.mark.parametrize("grid", [
    dict(PROD_GRID, number_energy_price=None, number_energy_price_export=None),
    dict(PROD_GRID, entity_energy_price="sensor.sem_tariff_current_import_rate",
         number_energy_price=None,
         entity_energy_price_export="sensor.sem_tariff_current_export_rate",
         number_energy_price_export=None),
])
async def test_no_price_or_a_price_sensor_says_nothing(hass, grid):
    checks = PriceChecks()
    provider = StaticTariffProvider(peak_rate=0.30, off_peak_rate=0.30,
                                    export_rate=0.075)
    checks.run(hass, provider, _ed(grid), currency="CHF", now_mono=0.0)
    assert _ids(hass) == set()


async def test_no_energy_dashboard_says_nothing(hass):
    PriceChecks().run(hass, StaticTariffProvider(), None, currency="CHF",
                      now_mono=0.0)
    assert _ids(hass) == set()


async def test_a_price_that_stays_unread_is_named_after_a_quarter_hour(hass):
    hass.states.async_set("sensor.price", "unavailable")
    provider = DynamicTariffProvider(hass, price_entity="sensor.price")
    provider.get_current_import_rate()
    checks = PriceChecks()
    checks.run(hass, provider, None, currency="EUR", now_mono=100.0)
    checks.run(hass, provider, None, currency="EUR",
               now_mono=100.0 + PRICE_DARK_REPAIR_S - 1)
    assert _ids(hass) == set(), "a short outage is not news"

    checks.run(hass, provider, None, currency="EUR",
               now_mono=100.0 + PRICE_DARK_REPAIR_S)
    assert _ids(hass) == {"import_price_not_read"}
    issue = ir.async_get(hass).async_get_issue(DOMAIN, "import_price_not_read")
    assert issue.translation_key == "import_price_not_read"
    assert issue.translation_placeholders == {"entity": "sensor.price"}
    assert "sem-cannot-read-your-price" in issue.learn_more_url

    # the price is back: the Repair goes
    hass.states.async_set("sensor.price", "0.21")
    provider.get_current_import_rate()
    checks.run(hass, provider, None, currency="EUR", now_mono=2000.0)
    assert _ids(hass) == set()


async def test_a_feed_in_sensor_that_is_gone_is_named(hass):
    """The test system's shape: the export price names a sensor that no
    longer exists."""
    hass.states.async_set("sensor.price", "0.2")
    provider = DynamicTariffProvider(hass, price_entity="sensor.price",
                                     feedin_entity="sensor.gone", export_rate=0.075)
    provider.get_current_import_rate()
    checks = PriceChecks()
    checks.run(hass, provider, None, currency="CHF", now_mono=0.0)
    checks.run(hass, provider, None, currency="CHF", now_mono=PRICE_DARK_REPAIR_S)
    assert _ids(hass) == {"export_price_not_read"}
    issue = ir.async_get(hass).async_get_issue(DOMAIN, "export_price_not_read")
    assert issue.translation_placeholders == {"entity": "sensor.gone"}


async def test_a_fixed_tariff_is_never_unread(hass):
    checks = PriceChecks()
    for t in (0.0, 5000.0):
        checks.run(hass, StaticTariffProvider(), None, currency="CHF", now_mono=t)
    assert _ids(hass) == set()


async def test_a_fake_provider_costs_nothing(hass):
    """Other tests hand the coordinator a MagicMock: no Repair, no error."""
    PriceChecks().run(hass, MagicMock(), MagicMock(), currency="CHF", now_mono=0.0)
    PriceChecks().run(hass, None, None, currency="CHF", now_mono=0.0)
    assert _ids(hass) == set()


async def test_a_reload_clears_what_an_earlier_load_left(hass):
    """The user changed the tariff: SEM reloads, and the checks start with
    no memory. A Repair that no longer applies must still go."""
    from custom_components.solar_energy_management.coordinator import repair_issues as ri

    ri.raise_price_not_read(hass, "export", entity="sensor.gone")
    ri.raise_dashboard_price_differs(hass, "import", dashboard=0.3, sem=0.36,
                                     currency="CHF")
    assert _ids(hass) == {"export_price_not_read", IMPORT_DIFFERS}

    PriceChecks().run(hass, StaticTariffProvider(peak_rate=0.36, off_peak_rate=0.36),
                      _ed(PROD_GRID), currency="CHF", now_mono=0.0)
    # the export price still differs (0.06 against 0.075); the other two went
    assert _ids(hass) == {EXPORT_DIFFERS}


# ── what the review found ─────────────────────────────────────────────────
def test_a_markup_on_a_fixed_price_is_not_a_typed_price():
    """SEM counts the typed 0.30 plus a markup. "Type the same price in
    both" could not make the two agree, so nothing is said."""
    p = MagicMock()
    p.is_flat_import = True
    p.peak_rate = 0.30
    p.get_current_import_rate.return_value = 0.34
    assert sem_fixed_price(p, "import") is None


async def test_a_tariff_with_no_price_sensor_found_says_so(hass):
    """No sensor to name: the text says SEM found none."""
    provider = DynamicTariffProvider(hass)
    provider.get_current_import_rate()
    assert not provider._price_entity
    checks = PriceChecks()
    checks.run(hass, provider, None, currency="CHF", now_mono=0.0)
    checks.run(hass, provider, None, currency="CHF", now_mono=PRICE_DARK_REPAIR_S)
    issue = ir.async_get(hass).async_get_issue(DOMAIN, "import_price_not_read")
    assert issue.translation_key == "import_price_no_sensor"
    assert not issue.translation_placeholders


async def test_a_grid_taken_out_of_the_dashboard_takes_its_repair_along(hass):
    checks = PriceChecks()
    provider = StaticTariffProvider(peak_rate=0.36, off_peak_rate=0.36,
                                    export_rate=0.075)
    checks.run(hass, provider, _ed(PROD_GRID), currency="CHF", now_mono=0.0)
    assert _ids(hass) == {EXPORT_DIFFERS}
    # the dashboard could not be asked: that is not "no price"
    checks.run(hass, provider, None, currency="CHF", now_mono=10.0,
               dashboard_known=False)
    assert _ids(hass) == {EXPORT_DIFFERS}
    # it answered, and holds no grid any more
    checks.run(hass, provider, EnergyDashboardConfig(), currency="CHF",
               now_mono=20.0)
    assert _ids(hass) == set()


async def test_a_dark_price_after_a_reload_still_clears_when_it_reads(hass):
    """A Repair from before the reload, the sensor dark for a while longer,
    then a value: the new checks have never raised it, and still clear it."""
    from custom_components.solar_energy_management.coordinator import repair_issues as ri

    ri.raise_price_not_read(hass, "import", entity="sensor.price")
    hass.states.async_set("sensor.price", "unavailable")
    provider = DynamicTariffProvider(hass, price_entity="sensor.price")
    provider.get_current_import_rate()
    checks = PriceChecks()
    checks.run(hass, provider, None, currency="CHF", now_mono=0.0)
    assert _ids(hass) == {"import_price_not_read"}
    hass.states.async_set("sensor.price", "0.2")
    provider.get_current_import_rate()
    checks.run(hass, provider, None, currency="CHF", now_mono=60.0)
    assert _ids(hass) == set()


async def test_a_standing_repair_is_written_once(hass, monkeypatch):
    from custom_components.solar_energy_management.coordinator import price_checks as pc

    calls = []
    monkeypatch.setattr(pc, "raise_dashboard_price_differs",
                        lambda *a, **k: calls.append("differs"))
    monkeypatch.setattr(pc, "raise_price_not_read",
                        lambda *a, **k: calls.append("not_read"))
    provider = DynamicTariffProvider(hass, price_entity="sensor.price",
                                     export_rate=0.075)
    provider.get_current_import_rate()
    checks = PriceChecks()
    for i in range(200):
        checks.run(hass, provider, _ed(PROD_GRID), currency="CHF",
                   now_mono=10.0 * i)
    assert calls == ["differs", "not_read"]
