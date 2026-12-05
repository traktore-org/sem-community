"""(#1471) With no car, the strategy text says only that — no solar hint.

PROD, 05.12.2026: the car was unplugged and ``sensor.sem_charging_strategy``
read "solar_plus_cheap but EV disconnected [structural: below the solar
minimum (solar 300W < 1000W)]" — the structural label of a day idle was
glued onto the no-car reason. The label belongs to a plugged-in car that
waits; a missing car has nothing to bridge. The mode stays first: the Now
card reads it (``splitStrategyReason``).
"""
import pytest

from custom_components.solar_energy_management.coordinator import decide as D
from custom_components.solar_energy_management.coordinator.charger_types import (
    ChargerEnergy,
    ChargerIntent,
    ChargerPower,
    ChargerView,
    FleetContext,
)
from custom_components.solar_energy_management.coordinator.reason_codes import (
    CHARGER_NO_CAR,
)

MODES = ["solar_only", "min_plus_solar", "solar_plus_battery",
         "solar_plus_cheap", "always_max"]


def _view(mode, *, connected, solar_w=300.0):
    return ChargerView(
        power=ChargerPower(charger_id="wb", power_w=0.0, connected=connected,
                           charging=False, plug_known=True),
        energy=ChargerEnergy(charger_id="wb"),
        mode=mode,
        config={"ev_min_current": 6, "ev_phases": 3, "ev_voltage": 230,
                "ev_max_current": 16},
        fleet=FleetContext(is_night=False, solar_w=solar_w, min_solar_w=1000.0,
                           battery_soc=20.0, buffer_soc=70.0, home_w=500.0),
    )


@pytest.mark.parametrize("mode", MODES)
def test_no_car_reason_has_no_solar_hint(mode):
    d = D.decide(_view(mode, connected=False))
    assert d.intent is ChargerIntent.IDLE
    assert d.reason_code == CHARGER_NO_CAR
    assert "[structural" not in d.reason
    assert "no car plugged in" in d.reason
    assert d.reason.startswith(mode)          # the Now card reads the mode


def test_plugged_in_car_keeps_the_solar_hint():
    d = D.decide(_view("solar_only", connected=True, solar_w=300.0))
    assert d.intent is ChargerIntent.IDLE
    assert "[structural" in d.reason
