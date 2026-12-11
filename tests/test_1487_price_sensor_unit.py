"""(#1487) HA's Energy dashboard lists a price sensor only when its unit is
"<currency>/kWh". SEM's import and export price carry that unit, in the
house currency, so the Energy dashboard can count money with SEM's price."""
from unittest.mock import MagicMock

import pytest

from custom_components.solar_energy_management.sensor import (
    SENSOR_TYPES,
    SEMSolarSensor,
)

PRICE_KEYS = ("tariff_current_import_rate", "tariff_current_export_rate",
              "heat_pump_cost_of_heat")


def _sensor(key, currency):
    coordinator = MagicMock()
    coordinator.hass.config.currency = currency
    coordinator.data = None
    desc = next(d for d in SENSOR_TYPES if getattr(d, "key", None) == key)
    return SEMSolarSensor(coordinator=coordinator, description=desc, entry_id="e")


@pytest.mark.parametrize("key", PRICE_KEYS)
@pytest.mark.parametrize("currency", ["CHF", "EUR"])
def test_price_sensor_unit_is_currency_per_kwh(key, currency):
    s = _sensor(key, currency)
    assert s.native_unit_of_measurement == f"{currency}/kWh"


def test_the_energy_dashboard_accepts_the_unit():
    """The same check HA's energy validator uses for a price entity."""
    from homeassistant.components.energy.validate import ENERGY_PRICE_UNITS
    for key in PRICE_KEYS[:2]:
        unit = _sensor(key, "EUR").native_unit_of_measurement
        assert unit.endswith(ENERGY_PRICE_UNITS), unit


# ── the stored price history takes the new unit once ──────────────────────

from datetime import timedelta  # noqa: E402

from homeassistant.components.recorder.statistics import (  # noqa: E402
    async_import_statistics,
    get_metadata,
)
from homeassistant.util import dt as dt_util  # noqa: E402
from pytest_homeassistant_custom_component.components.recorder.common import (  # noqa: E402
    async_wait_recording_done,
)

from custom_components.solar_energy_management.sensor import (  # noqa: E402
    _label_unitless_statistics,
)

EID = "sensor.sem_tariff_current_import_rate"


async def _history(hass, unit):
    start = dt_util.utcnow().replace(minute=0, second=0, microsecond=0) - timedelta(hours=3)
    meta = {"has_mean": True, "has_sum": False, "mean_type": 1, "name": None,
            "source": "recorder", "statistic_id": EID, "unit_of_measurement": unit,
            "unit_class": None}
    async_import_statistics(hass, meta, [
        {"start": start + timedelta(hours=h), "mean": 0.36, "min": 0.36, "max": 0.36}
        for h in range(2)])
    await async_wait_recording_done(hass)


async def _unit(hass):
    from homeassistant.components.recorder import get_instance
    meta = await get_instance(hass).async_add_executor_job(
        lambda: get_metadata(hass, statistic_ids={EID}))
    return meta[EID][1]["unit_of_measurement"] if EID in meta else "absent"


async def test_a_history_without_unit_takes_the_new_one(recorder_mock, hass):
    await _history(hass, None)
    assert await _label_unitless_statistics(hass, EID, "CHF/kWh")
    await async_wait_recording_done(hass)
    assert await _unit(hass) == "CHF/kWh"


async def test_a_history_with_a_unit_is_left_alone(recorder_mock, hass):
    await _history(hass, "EUR/kWh")
    assert not await _label_unitless_statistics(hass, EID, "CHF/kWh")
    await async_wait_recording_done(hass)
    assert await _unit(hass) == "EUR/kWh"


async def test_no_history_changes_nothing(recorder_mock, hass):
    assert not await _label_unitless_statistics(hass, EID, "CHF/kWh")
    assert await _unit(hass) == "absent"


async def test_without_a_recorder_it_does_nothing(hass):
    assert not await _label_unitless_statistics(hass, EID, "CHF/kWh")


async def test_a_refused_write_is_not_raised(recorder_mock, hass, monkeypatch):
    """The label runs on a task after start: an error there must stay inside."""
    from homeassistant.components.recorder import get_instance

    await _history(hass, None)

    def _refuse(*args, **kwargs):
        raise RuntimeError("recorder said no")

    monkeypatch.setattr(
        get_instance(hass), "async_update_statistics_metadata", _refuse)
    assert not await _label_unitless_statistics(hass, EID, "CHF/kWh")
    await async_wait_recording_done(hass)
    assert await _unit(hass) is None
