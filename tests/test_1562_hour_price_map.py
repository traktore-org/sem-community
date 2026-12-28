"""#1562 — a map of hour → price is a price curve too.

Energy Hub Poland's "Current price DYNAMIC" sensor keeps its hours in
``today_prices`` / ``tomorrow_prices``: a map of the hour of the day
(0–23) to the price. SEM knew neither the names nor the shape (it read
lists only), so the buy price had no cheap hours ("No prices available")
and a feed-in curve fell back to the price now for every hour.

The day-keyed parser now reads an hour map under every day-keyed name.
Keys may be an hour (int, or its digits as text once the map went through
JSON), a clock time ("13:15"), or a full timestamp. A key it cannot read,
or an hour outside 0–23 (a 1–24 count), refuses the whole map: a wrong
curve is worse than none (class 34).
"""
from __future__ import annotations

from datetime import timedelta
from unittest.mock import MagicMock

import pytest

from homeassistant.util import dt as dt_util

from custom_components.solar_energy_management.tariff.tariff_provider import (
    DAY_KEYED_PRICE_ATTRS,
    DynamicTariffProvider,
    _flat_list_base,
)

PRICE = "sensor.energy_hub_poland_current_price_dynamic"
FEEDIN = "sensor.energy_hub_poland_current_price_dynamic_sell"

# Every name whose day is clear from the name — read from the parser, not
# retyped (class 24).
DAY_KEYS = [k for k in DAY_KEYED_PRICE_ATTRS if _flat_list_base(k) is not None]


def _midnight():
    return dt_util.now().replace(hour=0, minute=0, second=0, microsecond=0)


def _state(value, attributes):
    st = MagicMock()
    st.state = str(value)
    st.attributes = attributes
    st.last_updated = dt_util.now()
    return st


def _provider(price_attrs=None, feedin_attrs=None):
    states = {PRICE: _state(0.61, price_attrs or {})}
    if feedin_attrs is not None:
        states[FEEDIN] = _state(0.33, feedin_attrs)
    hass = MagicMock()
    hass.states.get = MagicMock(side_effect=lambda eid: states.get(eid))
    hass.states.async_all = MagicMock(return_value=[])
    return DynamicTariffProvider(
        hass, price_entity=PRICE,
        feedin_entity=FEEDIN if feedin_attrs is not None else None,
        currency="PLN", classification_mode="percentile",
    )


def _today_map():
    """The reporter's shape: int hour → gross PLN/kWh, cheap at night."""
    return {h: round(0.40 + 0.03 * h, 4) for h in range(24)}


def _tomorrow_map():
    return {h: round(0.50 + 0.01 * h, 4) for h in range(24)}


class TestTheReportersSensor:

    def test_today_and_tomorrow_hour_maps_give_48_hours(self):
        p = _provider({"today_prices": _today_map(),
                       "tomorrow_prices": _tomorrow_map(),
                       "vat_rate": "23%"})
        prices = p._read_prices_list()
        midnight = _midnight()
        assert len(prices) == 48
        assert prices[0].timestamp == midnight
        assert prices[13].timestamp == midnight + timedelta(hours=13)
        assert prices[13].price == _today_map()[13]
        assert prices[24].timestamp == midnight + timedelta(days=1)
        assert prices[24].price == _tomorrow_map()[0]
        assert p._last_parsed_attribute == "today_prices"
        assert p._last_parsed_gap_seconds == 3600.0
        assert p._no_price_array_warned is False

    def test_cheapest_hours_come_from_the_map(self):
        """The plan finds the cheap hours the map names."""
        today = {h: 1.20 for h in range(24)}
        today.update({2: 0.30, 3: 0.31, 4: 0.32})
        p = _provider({"today_prices": today})
        midnight = _midnight()
        assert p.get_price_at(midnight + timedelta(hours=3, minutes=20)) == 0.31
        assert p.get_price_at(midnight + timedelta(hours=9)) == 1.20

    def test_hour_keys_as_text_after_json(self):
        """A map that went through JSON (recorder, a template) has text
        keys; they are the same hours."""
        p = _provider({"today_prices": {str(h): v for h, v in _today_map().items()}})
        prices = p._read_prices_list()
        assert len(prices) == 24
        assert prices[7].timestamp == _midnight() + timedelta(hours=7)
        assert prices[7].price == _today_map()[7]

    def test_an_empty_map_is_no_curve_and_says_so(self):
        """The integration's shape before its first fetch."""
        p = _provider({"today_prices": {}, "tomorrow_prices": {}})
        assert p._read_prices_list() == []
        assert p._no_price_array_warned is True

    def test_the_sell_price_reads_its_own_hours(self):
        """As the feed-in entity, each hour is priced at its own hour, not
        at the price now (0.33)."""
        p = _provider(feedin_attrs={"today_prices": _today_map()})
        midnight = _midnight()
        assert p.get_export_rate_at(midnight + timedelta(hours=10)) == _today_map()[10]
        assert p.get_export_rate_at(
            midnight + timedelta(hours=14, minutes=30)) == _today_map()[14]


class TestNothingIsGuessed:

    def test_a_missing_price_skips_that_hour_only(self):
        today = _today_map()
        today[5] = None
        p = _provider({"today_prices": today})
        prices = p._read_prices_list()
        assert len(prices) == 23
        assert all(pp.timestamp != _midnight() + timedelta(hours=5) for pp in prices)
        six = [pp for pp in prices if pp.timestamp == _midnight() + timedelta(hours=6)]
        assert six and six[0].price == today[6]

    @pytest.mark.parametrize("bad", [
        {h: 0.5 for h in range(1, 25)},          # 1–24 count: hour 24
        {**{h: 0.5 for h in range(24)}, -1: 0.5},
        {**{h: 0.5 for h in range(24)}, "average": 0.5},
        {True: 0.5, 0: 0.4, 2: 0.3},             # True would read as hour 1
        {**{h: 0.5 for h in range(24)}, 13.5: 0.5},
        {**{h: 0.5 for h in range(24)}, "2026-12-28": 0.5},  # a day, no slot
        # a 1–24 count as clock times: Python 3.14 reads "24:00" as 00:00
        {f"{h:02d}:00": 0.5 for h in range(1, 25)},
        {**{h: 0.5 for h in range(24)}, "1315": 0.5},   # 3.14 reads 13:15
        {**{h: 0.5 for h in range(24)}, "9" * 5000: 0.5},  # no int() error
    ])
    def test_a_key_it_cannot_read_refuses_the_whole_map(self, bad):
        p = _provider({"today_prices": bad})
        assert p._read_prices_list() == []

    def test_nan_is_not_a_price(self):
        today = _today_map()
        today[4] = float("nan")
        today[8] = "nan"
        prices = _provider({"today_prices": today})._read_prices_list()
        assert len(prices) == 22
        assert all(pp.price == pp.price for pp in prices)

    def test_a_number_too_big_for_a_float_is_skipped(self):
        today = _today_map()
        today[9] = 10 ** 400
        prices = _provider({"today_prices": today})._read_prices_list()
        assert len(prices) == 23

    def test_a_bool_is_not_a_price(self):
        today = _today_map()
        today[0] = True
        prices = _provider({"today_prices": today})._read_prices_list()
        assert len(prices) == 23
        assert prices[0].timestamp == _midnight() + timedelta(hours=1)

    def test_hour_keys_need_a_day_in_the_name(self):
        """``prices`` names no day, so an hour has no date."""
        assert _flat_list_base("prices") is None
        assert _provider({"prices": _today_map()})._read_prices_list() == []

    def test_timestamp_keys_carry_their_own_day(self):
        """Full timestamps need no day in the name, as dict slots do."""
        midnight = _midnight()
        prices_map = {(midnight + timedelta(hours=h)).isoformat(): 0.2 + 0.01 * h
                      for h in range(24)}
        prices = _provider({"prices": prices_map})._read_prices_list()
        assert len(prices) == 24
        assert prices[3].timestamp == midnight + timedelta(hours=3)
        assert prices[3].price == pytest.approx(0.23)

    def test_clock_time_keys_read_quarter_hours(self):
        midnight = _midnight()
        quarter = {f"{m // 60:02d}:{m % 60:02d}": 0.3 + 0.001 * (m // 15)
                   for m in range(0, 24 * 60, 15)}
        p = _provider({"today_prices": quarter})
        prices = p._read_prices_list()
        assert len(prices) == 96
        assert prices[1].timestamp == midnight + timedelta(minutes=15)
        assert p._last_parsed_gap_seconds == 900.0


class TestEveryDayNameReadsAMap:

    def test_the_reporters_names_are_known(self):
        assert "today_prices" in DAY_KEYED_PRICE_ATTRS
        assert "tomorrow_prices" in DAY_KEYED_PRICE_ATTRS

    def test_there_are_day_names_to_check(self):
        """Floor: an empty list would let the check below pass on nothing."""
        assert len(DAY_KEYS) >= 8

    @pytest.mark.parametrize("key", DAY_KEYS)
    def test_each_day_name_reads_an_hour_map(self, key):
        p = _provider({key: _today_map()})
        prices = p._read_prices_list()
        assert len(prices) == 24, f"hour map under {key!r} was dropped"
        base = _midnight() + (timedelta(days=1) if "tomorrow" in key else timedelta())
        assert prices[0].timestamp == base
        assert p._last_parsed_attribute == key


class TestTheListShapesRefuseNanToo:
    """The same parser's list shapes: "nan" is a float that fails every
    compare, so it is no price either."""

    def test_a_flat_list(self):
        values = [0.2] * 24
        values[3] = float("nan")
        prices = _provider({"today": values})._read_prices_list()
        assert len(prices) == 23
        assert all(pp.timestamp != _midnight() + timedelta(hours=3) for pp in prices)

    def test_a_list_of_slots(self):
        midnight = _midnight()
        raw = [{"start": (midnight + timedelta(hours=h)).isoformat(),
                "value": "nan" if h == 6 else 0.2} for h in range(24)]
        prices = _provider({"raw_today": raw})._read_prices_list()
        assert len(prices) == 23

    def test_a_forecasts_list(self):
        midnight = _midnight()
        rows = [{"start_time": (midnight + timedelta(hours=h)).isoformat(),
                 "per_kwh": float("inf") if h == 2 else 0.2} for h in range(24)]
        prices = _provider({"forecasts": rows})._read_prices_list()
        assert len(prices) == 23
