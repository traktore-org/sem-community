"""The tariff provider answers safely when its price data is odd (#1523).

Proves:
* a provider that overrides nothing has no cheap rate, passes a forecast
  minimum through and prices its export once;
* two rates of zero are one rate;
* the Nord Pool service fetch needs a configured entry, skips every broken
  row, stores prices per kWh and names the provider;
* which entity ids pass as a price entity;
* provider detection takes a known price entity that reads, and aWATTar;
* a curve that mixes clock times with and without a zone gives "no price"
  (never a wrong one), and the tier memory starts over;
* a feed-in price that is no number falls back to the set export rate.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from custom_components.solar_energy_management.tariff import (
    tariff_provider as tp,
)
from custom_components.solar_energy_management.tariff.tariff_provider import (
    DynamicTariffProvider,
    PricePoint,
    StaticTariffProvider,
    TariffData,
    TariffProvider,
)

UTC = timezone.utc


# ── stand-ins ─────────────────────────────────────────────────────────────

class _States:
    """A state registry: ``get`` gives a state or None."""

    def __init__(self, mapping=None):
        self._m = dict(mapping or {})

    def set(self, entity_id, state, attributes=None):
        self._m[entity_id] = SimpleNamespace(
            entity_id=entity_id, state=str(state),
            attributes=dict(attributes or {}), last_updated=object())

    def get(self, entity_id):
        return self._m.get(entity_id)

    def async_all(self, domain=None):
        return [s for eid, s in self._m.items()
                if domain is None or eid.startswith(f"{domain}.")]


class _Services:
    def __init__(self, answers=(), available=True):
        self.answers = list(answers)
        self.available = available
        self.calls = []

    def has_service(self, domain, service):
        return self.available

    async def async_call(self, domain, service, data, **kwargs):
        self.calls.append((domain, service, dict(data), kwargs))
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer


def _hass(*, entries=(), answers=()):
    return SimpleNamespace(
        states=_States(),
        services=_Services(answers),
        config_entries=SimpleNamespace(
            async_entries=lambda domain: list(entries)),
    )


def _hourly(start, prices):
    return [PricePoint(timestamp=start + timedelta(hours=i), price=p)
            for i, p in enumerate(prices)]


# ── module helpers ────────────────────────────────────────────────────────

def test_an_empty_list_has_its_quantile_at_index_zero():
    assert tp._quantile_index(0, 0.75) == 0
    assert tp._quantile_index(-2, 0.75) == 0


def test_a_map_key_that_is_a_time_is_taken_as_it_is():
    when = datetime(2026, 12, 31, 14, tzinfo=UTC)
    assert tp._map_key_time(when, None) is when


def test_a_map_key_that_only_looks_like_a_time_is_refused():
    assert tp._map_key_time("2026-99-99T25:00", None) is None


# ── the base class and the static provider ────────────────────────────────

class _Plain(TariffProvider):
    """A provider that overrides only what it must."""

    def get_current_import_rate(self):
        return 0.30

    def get_current_export_rate(self):
        return 0.08

    def get_price_level(self):
        return None

    def get_tariff_data(self):
        return TariffData()

    def get_price_at(self, when):
        return None


class TestDefaults:
    def test_the_spot_export_rate_is_the_export_rate(self):
        assert _Plain().get_current_spot_export_rate() == 0.08

    def test_a_forecast_minimum_passes_through(self):
        assert _Plain().effective_import_floor(0.12) == 0.12

    def test_there_is_no_cheap_rate(self):
        assert _Plain().has_cheap_rate() is False


def test_two_rates_of_zero_are_one_rate():
    free = StaticTariffProvider(peak_rate=0.0, off_peak_rate=0.0)
    assert free._rates_differ() is False
    assert free.has_cheap_rate() is False


# ── the Nord Pool service fetch ───────────────────────────────────────────

NORDPOOL_ENTRY = SimpleNamespace(entry_id="np-entry")


class TestServicePrices:
    async def test_without_a_nord_pool_entry_nothing_is_fetched(self):
        hass = _hass(entries=[])
        provider = DynamicTariffProvider(hass)

        assert await provider.async_refresh_service_prices() is False
        assert hass.services.calls == []

    async def test_broken_rows_are_skipped_and_prices_stored_per_kwh(self):
        good = "2026-12-31T14:00:00+01:00"
        hass = _hass(entries=[NORDPOOL_ENTRY], answers=[
            "no table at all",                      # today's answer
            {"CH": [
                "junk",
                {"start": None, "price": 5.0},
                {"start": good, "price": None},
                {"start": "half past two", "price": 50.0},
                {"start": good, "price": "n/a"},
                {"start": good, "price": 120.0},    # per MWh
            ]},
        ])
        provider = DynamicTariffProvider(hass)

        assert await provider.async_refresh_service_prices() is True

        assert [(p.timestamp, p.price) for p in provider._service_prices] == [
            (datetime.fromisoformat(good), pytest.approx(0.12))]
        assert provider._provider_name == "nordpool_official"
        asked = [(c[0], c[1], c[2]["config_entry"]) for c in hass.services.calls]
        assert asked == [("nordpool", "get_prices_for_date", "np-entry")] * 2

    async def test_a_fetch_without_one_good_row_is_a_failure(self):
        hass = _hass(entries=[NORDPOOL_ENTRY], answers=[
            {"CH": [{"start": None, "price": 1.0}]}, ["not", "a", "dict"]])
        provider = DynamicTariffProvider(hass)

        assert await provider.async_refresh_service_prices() is False
        assert provider._service_prices == []
        assert provider._service_prices_failed_at is not None
        # the next cycle does not ask again at once
        assert await provider.async_refresh_service_prices() is False
        assert len(hass.services.calls) == 2


@pytest.mark.parametrize("entity_id, expected", [
    ("sensor.nord_pool_ch_current_price", True),
    ("sensor.electricity_price_home", True),
    ("sensor.amber_home_general_price", True),
    ("sensor.octopus_energy_electricity_current_rate", True),
    ("sensor.nordpool_kwh_ch", True),
    ("sensor.awattar_price", True),
    ("sensor.amber_home_feed_in", False),
    ("sensor.living_room_temperature", False),
])
def test_which_entities_pass_as_a_price_entity(entity_id, expected):
    assert DynamicTariffProvider.is_price_entity_candidate(entity_id) \
        is expected


# ── provider detection ────────────────────────────────────────────────────

class TestDetectProvider:
    def test_a_known_price_entity_that_reads_is_custom(self):
        hass = _hass()
        hass.states.set("sensor.my_price", 0.27)
        provider = DynamicTariffProvider(hass)
        provider._price_entity = "sensor.my_price"   # found earlier

        assert provider.detect_provider() == "custom"
        assert provider._provider_name == "custom"

    def test_awattar_is_found_by_its_sensor(self):
        hass = _hass()
        hass.states.set("sensor.awattar", 0.21)
        provider = DynamicTariffProvider(hass)

        assert provider.detect_provider() == "awattar"
        assert provider._price_entity == "sensor.awattar"
        assert provider._provider_name == "awattar"


# ── clock times with and without a zone ───────────────────────────────────

NAIVE_DAY = datetime(2026, 12, 31)
AWARE_DAY = datetime(2026, 12, 31, tzinfo=UTC)


class TestMixedClocks:
    def test_a_cached_curve_on_another_clock_is_a_miss(self):
        provider = DynamicTariffProvider(_hass())
        provider._prices_cache = _hourly(NAIVE_DAY, [0.1, 0.2, 0.3])
        assert provider._cached_price_for(
            AWARE_DAY + timedelta(hours=1)) is None
        # the same curve answers on its own clock
        assert provider._cached_price_for(
            NAIVE_DAY + timedelta(hours=1)) == 0.2

    def test_the_tier_memory_starts_over(self):
        provider = DynamicTariffProvider(_hass())
        # what an earlier parse (with a zone) remembered
        provider._tier_ledger = {0.1: AWARE_DAY - timedelta(days=1),
                                 0.55: AWARE_DAY - timedelta(days=1)}
        provider._prices_cache = _hourly(
            NAIVE_DAY, [0.1] * 7 + [0.3] * 13 + [0.1] * 4)

        tiers = provider._discrete_tiers()

        assert tiers == [0.1, 0.3], "the old 0.55 tier must be gone"
        assert provider._tier_ledger == {
            0.1: NAIVE_DAY + timedelta(hours=23),
            0.3: NAIVE_DAY + timedelta(hours=19)}

    def test_price_changes_on_another_clock_are_unknown(self):
        hass = _hass()
        hass.states.set("sensor.price", 0.2, {"forecasts": [
            {"start_time": (AWARE_DAY + timedelta(hours=h)).isoformat(),
             "per_kwh": p}
            for h, p in enumerate([0.2, 0.2, 0.3, 0.3])]})
        provider = DynamicTariffProvider(hass, price_entity="sensor.price")

        assert provider.price_changes(
            NAIVE_DAY, NAIVE_DAY + timedelta(days=1)) == []
        # on the curve's own clock the change at 02:00 is seen
        assert AWARE_DAY + timedelta(hours=2) in provider.price_changes(
            AWARE_DAY - timedelta(hours=1), AWARE_DAY + timedelta(days=1))


def test_without_two_prices_the_slot_length_is_unknown():
    assert DynamicTariffProvider(_hass()).detect_slot_hours() is None


# ── the import floor ──────────────────────────────────────────────────────

def test_a_price_read_that_raises_leaves_the_minimum_as_it_is(monkeypatch):
    provider = DynamicTariffProvider(_hass(), grid_import_surcharge=0.05)

    def _boom():
        raise RuntimeError("state machine gone")
    monkeypatch.setattr(provider, "_read_current_price", _boom)

    # no correction factor, the surcharge once
    assert provider.effective_import_floor(0.10) == pytest.approx(0.15)


# ── the feed-in price ─────────────────────────────────────────────────────

FEED_IN = "sensor.feed_in_price"


def _feed_in_provider(state, forecasts):
    hass = _hass()
    hass.states.set(FEED_IN, state, {"forecasts": forecasts})
    provider = DynamicTariffProvider(hass, export_rate=0.075)
    provider._feedin_entity = FEED_IN
    return provider


def _slots(start, prices, minutes=60):
    return [{"start_time": (start + timedelta(minutes=minutes * i)).isoformat(),
             "per_kwh": p} for i, p in enumerate(prices)]


class TestFeedIn:
    def test_a_feed_in_price_that_is_no_number_gives_the_set_rate(self):
        provider = _feed_in_provider("n/a", [])
        assert provider.get_current_spot_export_rate() == 0.075

    def test_a_slot_given_twice_is_read_once(self):
        slots = _slots(AWARE_DAY, [0.04, 0.05, 0.06])
        provider = _feed_in_provider(0.05, slots + [dict(slots[1], per_kwh=9)])

        curve = provider._read_export_curve()

        assert [p.price for p in curve] == [0.04, 0.05, 0.06]

    def test_a_quarter_hour_curve_is_read_at_its_own_slot_length(self):
        provider = _feed_in_provider(
            0.05, _slots(AWARE_DAY, [0.04, 0.05, 0.06, 0.07], minutes=15))

        assert len(provider._read_export_curve()) == 4
        assert provider._export_gap_seconds == 900.0
        assert provider.get_export_rate_at(
            AWARE_DAY + timedelta(minutes=20)) == 0.05

    def test_a_curve_on_mixed_clocks_is_no_curve(self):
        mixed = _slots(AWARE_DAY, [0.04]) + _slots(
            NAIVE_DAY + timedelta(hours=1), [0.05])
        provider = _feed_in_provider(0.033, mixed)

        assert provider._read_export_curve() == []
        # the plan then prices export at the live feed-in value
        assert provider.get_export_rate_at(AWARE_DAY) == 0.033

    def test_a_question_on_another_clock_gets_the_live_value(self):
        provider = _feed_in_provider(
            0.033, _slots(AWARE_DAY, [0.04, 0.05, 0.06]))

        assert provider.get_export_rate_at(
            NAIVE_DAY + timedelta(hours=1)) == 0.033
