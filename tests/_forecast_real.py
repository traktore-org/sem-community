"""(#1362) A forecast reader of the REAL shape for stand-in coordinators.

``ForecastReader`` answers through its ``forecast_data`` property, and the
availability is on that data (``ForecastData.available``), not on the reader.
A ``SimpleNamespace(available=True, ...)`` reader passed tests while every
real install read "no forecast". Build readers here so a renamed attribute
fails the tests that use them."""
from __future__ import annotations

from custom_components.solar_energy_management.coordinator.forecast_reader import (
    ForecastData,
    ForecastReader,
)


def real_reader(*, available=True, remaining=0.0, tomorrow=0.0,
                today=None) -> ForecastReader:
    """A ``ForecastReader`` (no hass, no read) holding this forecast."""
    reader = ForecastReader.__new__(ForecastReader)
    reader._last_data = ForecastData(
        forecast_today_kwh=remaining if today is None else today,
        forecast_tomorrow_kwh=tomorrow,
        forecast_remaining_today_kwh=remaining,
        available=available,
        source="open_meteo" if available else "none")
    return reader


def assert_real_shape() -> None:
    """The names the coordinator reads exist where it reads them."""
    assert isinstance(ForecastReader.__dict__.get("forecast_data"), property)
    assert not hasattr(ForecastReader, "available")
    fields = ForecastData.__dataclass_fields__
    for name in ("available", "forecast_remaining_today_kwh",
                 "forecast_tomorrow_kwh"):
        assert name in fields, name
