"""(#1462 follow-up) A charger without a row sensor never reads the fleet sum.

``_this_charger_power`` falls back when the charger's settings row is gone
(renamed or removed id) or has no power sensor. With one charger the fleet
value is that charger's draw. With several it is a sibling's: the fallback
now reads the charger's own value, else 0 W, and logs it once.
"""
from __future__ import annotations

import logging
from types import SimpleNamespace

from custom_components.solar_energy_management.coordinator.ev_control import (
    EVControlMixin,
)
from custom_components.solar_energy_management.coordinator.types import (
    PowerReadings,
)

from .cycle_rig import make_hass

A, B = "wb_a", "wb_b"


def _host(chargers, rows, states=None):
    """A real mixin host: real ``_charger_config_for`` and ``_ev_devices``."""
    h = EVControlMixin.__new__(EVControlMixin)
    h.hass = make_hass(states or {})
    h.config = {"ev_chargers": rows}
    h._ev_devices = {c: SimpleNamespace(device_id=c, power_entity_id=pe)
                     for c, pe in chargers.items()}
    h._ev_device = h._ev_devices[next(iter(chargers))]
    h._current_pcc = None
    return h


def _power(fleet_w, per=None):
    p = PowerReadings()
    p.ev_power = float(fleet_w)
    p.ev_power_per_charger = dict(per or {})
    return p


def _row(cid):
    return {"id": cid, "ev_charging_power_sensor": f"sensor.{cid}_power"}


def test_b_without_a_row_reads_zero_not_a_draw(caplog):
    h = _host({A: None, B: None}, [_row(A)],
              {f"sensor.{A}_power": ("5000", {"unit_of_measurement": "W"})})
    p = _power(5000.0)
    assert h._this_charger_power(h._ev_devices[A], p) == 5000.0
    with caplog.at_level(logging.WARNING):
        assert h._this_charger_power(h._ev_devices[B], p) == 0.0
        assert h._this_charger_power(h._ev_devices[B], p) == 0.0
    said = [r for r in caplog.records if B in r.getMessage()]
    assert len(said) == 1, "logged once per charger"


def test_b_without_a_row_reads_its_own_sensor():
    h = _host({A: None, B: "sensor.b_own"}, [_row(A)],
              {f"sensor.{A}_power": ("5000", {"unit_of_measurement": "W"}),
               "sensor.b_own": ("1.2", {"unit_of_measurement": "kW"})})
    assert h._this_charger_power(h._ev_devices[B], _power(6200.0)) == 1200.0


def test_b_without_a_row_reads_the_readers_own_value_first():
    h = _host({A: None, B: "sensor.b_own"}, [_row(A)],
              {"sensor.b_own": ("999", {"unit_of_measurement": "W"})})
    p = _power(6200.0, per={A: 5000.0, B: 1200.0})
    assert h._this_charger_power(h._ev_devices[B], p) == 1200.0


def test_one_charger_with_no_row_keeps_the_fleet_value():
    h = _host({A: None}, [])
    assert h._this_charger_power(h._ev_devices[A], _power(4200.0)) == 4200.0


def test_a_row_sensor_still_wins():
    h = _host({A: None, B: "sensor.b_own"}, [_row(A), _row(B)],
              {f"sensor.{B}_power": ("3000", {"unit_of_measurement": "W"}),
               "sensor.b_own": ("999", {"unit_of_measurement": "W"})})
    assert h._this_charger_power(h._ev_devices[B], _power(8000.0)) == 3000.0
