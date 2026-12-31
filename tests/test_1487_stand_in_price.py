"""(#1487) HA's Energy dashboard counts money with SEM's price sensors. A
price SEM could not read is a stand-in (an average, or the configured flat
rate), and a stand-in must not look like a price there: the sensor holds the
last real price for the dark-read grace, then goes dark."""
from unittest.mock import MagicMock

from custom_components.solar_energy_management.sensor import (
    SENSOR_TYPES,
    SEMSolarSensor,
)
from custom_components.solar_energy_management.tariff.tariff_provider import (
    DynamicTariffProvider,
    StaticTariffProvider,
)

PRICE = "sensor.my_price"
FEEDIN = "sensor.my_feedin"
IMPORT_KEY = "tariff_current_import_rate"
EXPORT_KEY = "tariff_current_export_rate"


def _dynamic(hass, **kwargs):
    return DynamicTariffProvider(hass, price_entity=PRICE, **kwargs)


# ── the provider says whether the rate was read ───────────────────────────
async def test_a_read_price_is_read(hass):
    hass.states.async_set(PRICE, "0.21")
    p = _dynamic(hass)
    assert p.get_current_import_rate() == 0.21
    assert p.current_rate_is_read("import")


async def test_an_unreadable_price_is_a_stand_in(hass):
    hass.states.async_set(PRICE, "unavailable")
    p = _dynamic(hass)
    p.get_current_import_rate()
    assert not p.current_rate_is_read("import")


async def test_a_missing_price_entity_is_a_stand_in(hass):
    p = _dynamic(hass)
    p.get_current_import_rate()
    assert not p.current_rate_is_read("import")


async def test_before_the_first_read_nothing_is_read(hass):
    assert not _dynamic(hass).current_rate_is_read("import")


async def test_a_fixed_export_rate_is_the_users_own(hass):
    assert _dynamic(hass, export_rate=0.08).current_rate_is_read("export")


async def test_a_feed_in_entity_must_be_readable(hass):
    p = _dynamic(hass, feedin_entity=FEEDIN)
    assert not p.current_rate_is_read("export")
    hass.states.async_set(FEEDIN, "unavailable")
    assert not p.current_rate_is_read("export")
    hass.states.async_set(FEEDIN, "nan")
    assert not p.current_rate_is_read("export")
    hass.states.async_set(FEEDIN, "-0.02")
    assert p.current_rate_is_read("export")


async def test_a_fixed_tariff_is_always_read(hass):
    p = StaticTariffProvider()
    assert p.current_rate_is_read("import")
    assert p.current_rate_is_read("export")


# ── the sensor follows ────────────────────────────────────────────────────
def _sensor(key, provider):
    coordinator = MagicMock()
    coordinator.hass.config.currency = "CHF"
    coordinator.data = {IMPORT_KEY: 0.3387, EXPORT_KEY: 0.075}
    coordinator._tariff_provider = provider
    coordinator.last_update_success = True
    desc = next(d for d in SENSOR_TYPES if getattr(d, "key", None) == key)
    return SEMSolarSensor(coordinator=coordinator, description=desc, entry_id="e")


def _provider(read):
    p = MagicMock()
    p.current_rate_is_read.side_effect = lambda side: read[side]
    return p


def test_a_stand_in_never_read_before_is_dark():
    for key, side in ((IMPORT_KEY, "import"), (EXPORT_KEY, "export")):
        s = _sensor(key, _provider({"import": side != "import",
                                    "export": side != "export"}))
        s._update_from_coordinator()
        assert s.native_value is None, key
        assert s.available is False, key


def test_a_read_price_shows():
    s = _sensor(IMPORT_KEY, _provider({"import": True, "export": True}))
    s._update_from_coordinator()
    assert s.native_value == 0.3387
    assert s.available is True


def test_the_last_real_price_is_held_then_dark():
    read = {"import": True, "export": True}
    s = _sensor(IMPORT_KEY, _provider(read))
    s.coordinator.data = {IMPORT_KEY: 0.16}
    s._update_from_coordinator()
    assert s.native_value == 0.16

    read["import"] = False
    s.coordinator.data = {IMPORT_KEY: 0.3387}
    s._update_from_coordinator()
    assert s.native_value == 0.16, "the stand-in must not show"
    assert s.available is True

    s._last_good_at -= 10_000  # the grace is over
    s._update_from_coordinator()
    assert s.native_value is None
    assert s.available is False


def test_a_coordinator_without_a_provider_shows_the_value():
    """A fake coordinator in another test has no real provider: no change."""
    s = _sensor(IMPORT_KEY, MagicMock())
    s._update_from_coordinator()
    assert s.native_value == 0.3387
