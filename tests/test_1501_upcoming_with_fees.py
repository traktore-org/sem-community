"""(#1501) The price chart drew past prices with fees, future prices without.

@appel1 (Nord Pool SE3, 15-minute market, SEM 2.3.1) set the price basis to
"spot price excluding taxes", with VAT 25 %, a supplier markup, energy tax
and a grid import surcharge. At 17:25 ``sensor.sem_tariff_current_import_rate``
read 3.8224 SEK/kWh, while its ``upcoming`` list held 2.3832 for the same
quarter hour: the raw Nord Pool price. The chart takes the past from the
sensor's history (with fees) and the future from ``upcoming`` (without), so
the line dropped by a third at "now".

Root cause: the coordinator built ``upcoming`` from the raw list prices.
Every planner reads ``get_price_at`` (with fees), and so does the sensor's
own value. The raw list stays raw inside SEM (levels, order, the sell
break-even). What SEM shows is now on one basis: ``published_curve`` turns
each point into the import rate, and the dynamic schedule's ``avg_price``
does the same.
"""
from __future__ import annotations

from datetime import datetime, timedelta
from types import SimpleNamespace as NS
from unittest.mock import MagicMock

import pytest
from freezegun import freeze_time
from homeassistant.util import dt as dt_util

from custom_components.solar_energy_management.tariff.tariff_provider import (
    DynamicTariffProvider,
    PriceLevel,
    PricePoint,
    SpotMarketProvider,
    StaticTariffProvider,
)
from custom_components.solar_energy_management.tariff.calendar_provider import (
    CalendarTariffProvider,
)
from custom_components.solar_energy_management.tariff.value_layer import (
    settings_from_config,
)

#: The reporter's tariff, as typed in the options.
VALUE_OPTIONS = {
    "import_price_basis": "spot",
    "import_vat_percent": 25,
    "import_markup": 0.0651,
    "import_energy_tax": 0.36,
}
SURCHARGE = 0.3125
#: 17.12.2026, 17:25 — the reporter's table (the test zone's clock).
AT = "2026-12-17 17:25:00"


def _all_in(spot: float) -> float:
    """The reporter's own sum: (spot + markup + tax) × VAT + surcharge."""
    return (spot + 0.0651 + 0.36) * 1.25 + SURCHARGE


def _quarter_prices():
    """Today and tomorrow, 96 quarter-hour prices each; 17:15 is 2.38325."""
    today = [round(1.5 + 0.01 * i, 5) for i in range(96)]
    today[69] = 2.38325                       # 17:15–17:30
    tomorrow = [round(1.2 + 0.005 * i, 5) for i in range(96)]
    return {"today": today, "tomorrow": tomorrow}


def _provider(raw_now: float = 2.38325) -> DynamicTariffProvider:
    hass = MagicMock()
    state = MagicMock()
    state.state = str(raw_now)
    state.entity_id = "sensor.nordpool"
    state.attributes = _quarter_prices()
    hass.states.get = MagicMock(return_value=state)
    hass.states.async_all = MagicMock(return_value=[])
    prov = DynamicTariffProvider(hass, price_entity="sensor.nordpool",
                                 currency="SEK",
                                 classification_mode="percentile",
                                 grid_import_surcharge=SURCHARGE)
    prov.value_settings = settings_from_config(VALUE_OPTIONS)
    return prov


@pytest.mark.unit
def test_the_quarter_in_progress_is_the_sensor_value():
    """The reporter's row: 17:15–17:30 read 2.383 on the chart beside a
    sensor of 3.82. The point in progress IS the sensor's value."""
    with freeze_time(AT, tz_offset=0):
        prov = _provider()
        data = prov.get_tariff_data()
        curve = prov.published_curve(data)
        now = dt_util.now()
    assert data.current_import_rate == pytest.approx(_all_in(2.38325))
    first = curve[0]
    assert datetime.fromisoformat(first["t"]) <= now
    assert first["price"] == pytest.approx(data.current_import_rate, abs=1e-4)
    assert first["price"] == pytest.approx(3.8229, abs=1e-4)


@pytest.mark.unit
def test_every_point_is_what_the_plans_pay():
    """Each published point is the price the plans read for that slot
    (``get_price_at``), today and tomorrow — not the raw list."""
    with freeze_time(AT, tz_offset=0):
        prov = _provider()
        data = prov.get_tariff_data()
        curve = prov.published_curve(data)
        assert len(curve) == len(data.upcoming_prices) > 96
        for pt, raw in zip(curve, data.upcoming_prices, strict=True):
            t = datetime.fromisoformat(pt["t"])
            assert t == raw.timestamp
            assert pt["price"] == pytest.approx(prov.get_price_at(t), abs=1e-4)
            assert pt["price"] == pytest.approx(_all_in(raw.price), abs=1e-4)
    # SEM's own list stays raw: levels and the sell break-even read it
    assert data.upcoming_prices[0].price == pytest.approx(2.38325)


@pytest.mark.unit
def test_today_min_and_max_hold_every_point_of_today():
    """The chart's scale (today_min/max, with fees) must hold today's curve.
    The raw list sat below the whole range."""
    with freeze_time(AT, tz_offset=0):
        prov = _provider()
        data = prov.get_tariff_data()
        curve = prov.published_curve(data)
        today = dt_util.now().date()
    todays = [p["price"] for p in curve
              if dt_util.as_local(datetime.fromisoformat(p["t"])).date() == today]
    assert todays
    assert all(data.today_min_price - 1e-4 <= p <= data.today_max_price + 1e-4
               for p in todays)


@pytest.mark.unit
def test_the_day_schedule_price_has_the_fees():
    """``schedule_today`` sits on the same sensor and fills the chart where
    no other source covers a cell. Its ``avg_price`` was raw."""
    with freeze_time(AT, tz_offset=0):
        prov = _provider()
        data = prov.get_tariff_data()
        blocks = prov.get_schedule_for_day()
    assert len(blocks) > 1
    raw_today = _quarter_prices()["today"]

    def _quarter(hhmm: str) -> int:
        h, m = hhmm.split(":")
        return int(h) * 4 + int(m) // 15

    for b in blocks:
        assert data.today_min_price - 1e-4 <= b["avg_price"] <= data.today_max_price + 1e-4
        raw = raw_today[_quarter(b["start"]):_quarter(b["end"])]
        assert raw, b
        assert b["avg_price"] == pytest.approx(
            _all_in(sum(raw) / len(raw)), abs=1e-4)


@pytest.mark.unit
def test_no_fees_configured_keeps_the_list_as_it_was():
    """All-in price sensors (Tibber, most ENTSO-E setups) and no surcharge:
    the published curve is the list, to the 4th decimal, as before."""
    with freeze_time(AT, tz_offset=0):
        prov = _provider()
        prov.grid_import_surcharge = 0.0
        prov.value_settings = settings_from_config({})
        data = prov.get_tariff_data()
        curve = prov.published_curve(data)
    assert [p["price"] for p in curve] == [round(p.price, 4)
                                           for p in data.upcoming_prices]


@pytest.mark.unit
def test_a_point_with_no_level_keeps_its_absence_word():
    """(#994) the level is published as before; only the price moved."""
    t0 = datetime(2026, 12, 17, 17, 15, tzinfo=dt_util.UTC)
    prov = _provider()
    pts = [PricePoint(timestamp=t0, price=1.0, level=PriceLevel.CHEAP),
           PricePoint(timestamp=t0 + timedelta(minutes=15), price=1.1, level=None)]
    data = NS(upcoming_prices=pts, level_absence="no_prices")
    curve = prov.published_curve(data)
    assert [p["level"] for p in curve] == ["cheap", "no_prices"]
    assert curve[0]["price"] == pytest.approx(round(_all_in(1.0), 4))


@pytest.mark.unit
def test_a_provider_with_its_own_sum_publishes_that_sum():
    """``SpotMarketProvider`` adds its own grid fees and taxes. Its curve
    must carry the same sum as its rate now, not the value layer's."""
    hass = MagicMock()
    state = MagicMock()
    state.state = "0.20"
    state.entity_id = "sensor.spot"
    state.attributes = {"today": [0.20] * 24, "tomorrow": [0.30] * 24}
    hass.states.get = MagicMock(return_value=state)
    hass.states.async_all = MagicMock(return_value=[])
    prov = SpotMarketProvider(hass, price_entity="sensor.spot",
                              grid_fees=0.10, taxes=0.05)
    with freeze_time(AT, tz_offset=0):
        data = prov.get_tariff_data()
        curve = prov.published_curve(data)
        now = dt_util.now()
        assert prov.get_price_at(now) == pytest.approx(0.35)
    assert data.current_import_rate == pytest.approx(0.35)
    assert curve[0]["price"] == pytest.approx(0.35)


@pytest.mark.unit
@pytest.mark.parametrize("make", ["static", "calendar"])
def test_a_tariff_without_a_list_publishes_no_curve(make):
    """A typed price or a schedule has no list: nothing new is published."""
    hass = MagicMock()
    hass.states.get = MagicMock(return_value=None)
    if make == "static":
        prov = StaticTariffProvider(peak_rate=0.30, off_peak_rate=0.20)
    else:
        prov = CalendarTariffProvider(hass, peak_rate=0.30, off_peak_rate=0.20)
    prov.value_settings = settings_from_config(VALUE_OPTIONS)
    assert prov.published_curve(prov.get_tariff_data()) == []


@pytest.mark.unit
def test_the_dynamic_tariff_has_one_way_from_a_list_price_to_a_rate():
    """Every rate the dynamic tariff makes from its list goes through
    ``import_rate_for``. A second ``_import_value`` call there is how one
    reading gets the fees and its neighbour does not."""
    import ast
    import inspect

    from custom_components.solar_energy_management.tariff import tariff_provider

    tree = ast.parse(inspect.getsource(tariff_provider))
    found = {}
    for cls in tree.body:
        if isinstance(cls, ast.ClassDef) and cls.name in (
                "DynamicTariffProvider", "SpotMarketProvider"):
            found[cls.name] = [
                n.lineno for n in ast.walk(cls)
                if isinstance(n, ast.Attribute) and n.attr == "_import_value"]
    assert set(found) == {"DynamicTariffProvider", "SpotMarketProvider"}
    assert found == {"DynamicTariffProvider": [], "SpotMarketProvider": []}, (
        "use import_rate_for, not _import_value, in the dynamic tariff")


# ── the real coordinator and the real sensor, as on the install ──

async def _setup(hass, base, **options):
    from custom_components.solar_energy_management.tests.ha_plugin import MockConfigEntry
    entry = MockConfigEntry(domain=base.domain, version=base.version,
                            minor_version=base.minor_version,
                            data=dict(base.data), options=options,
                            title=base.title)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry.runtime_data


@pytest.mark.asyncio
async def test_the_price_sensor_and_its_curve_agree(sem_real_hass, sem_config_entry):
    """The reporter's setup end to end: Nord Pool spot without taxes, VAT,
    markup, energy tax and a surcharge. Every price on one flat day is
    2.38325 raw, so every published point must read what the sensor reads."""
    flat = {"today": [2.38325] * 96, "tomorrow": [2.38325] * 96}
    sem_real_hass.states.async_set(
        "sensor.test_spot_price", "2.38325",
        {"unit_of_measurement": "SEK/kWh", **flat})
    await _setup(sem_real_hass, sem_config_entry, tariff_mode="dynamic",
                 dynamic_tariff_entity="sensor.test_spot_price",
                 grid_import_surcharge=SURCHARGE, **VALUE_OPTIONS)
    st = sem_real_hass.states.get("sensor.sem_tariff_current_import_rate")
    assert st is not None, "no price sensor"
    value = float(st.state)
    assert value == pytest.approx(_all_in(2.38325), abs=1e-3)
    up = st.attributes["upcoming"]
    assert up, "no curve published"
    assert all(p["price"] == pytest.approx(value, abs=1e-3) for p in up)
    for b in st.attributes.get("schedule_today") or []:
        assert b["avg_price"] == pytest.approx(value, abs=1e-3)
