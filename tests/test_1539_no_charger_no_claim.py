"""(#1539) A home without a charger keeps no sun for a car.

Every install stores the default "At least" of 10 kWh, so a home with only a
battery counted 10 kWh of tomorrow's sun as taken.
"""
from __future__ import annotations

import pytest

from custom_components.solar_energy_management.coordinator.refill_estimate import (
    committed_ev_demand_kwh,
)


@pytest.mark.parametrize(("config", "kwh"), [
    ({"daily_ev_target": 10, "battery_soc_entity": "sensor.soc"}, 0.0),
    ({"daily_ev_target": 10, "ev_chargers": []}, 0.0),
    ({"daily_ev_target": 10, "ev_connected_sensor": ""}, 0.0),
    # the old single charger, wired without a list
    ({"daily_ev_target": 12, "ev_connected_sensor": "binary_sensor.plug"}, 12.0),
    ({"daily_ev_target": 10, "ev_chargers": [{"id": "a"}]}, 10.0),
    ({"daily_ev_target": 10, "ev_chargers": [{"id": "a", "daily_ev_target": 0}]}, 0.0),
])
def test_only_a_charger_claims_sun(config, kwh):
    assert committed_ev_demand_kwh(config) == kwh
