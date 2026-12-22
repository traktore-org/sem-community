"""#934 — a battery level held through a dark read carries its age.

``_hold_battery_soc`` holds the last accepted SOC through a dark cycle and
raises ``battery_soc_unavailable`` on EVERY such cycle. The hold also says
how long it has lasted: ``PowerReadings.battery_soc_stale_s``, seconds
since the last accepted read. (The charge-power cap that read it, charge
pacing, was removed in #1529; the reader's fact stays.)
"""
from __future__ import annotations

from unittest.mock import MagicMock, Mock

import pytest

from custom_components.solar_energy_management.consts.core import (
    BATTERY_SOC_STEP_CONFIRM_READS,
    SENSOR_DARK_READ_GRACE_S,
)
from custom_components.solar_energy_management.coordinator.sensor_reader import (
    SensorReader,
)
from custom_components.solar_energy_management.coordinator.types import (
    PowerReadings,
)


# ─── the reader: a held value carries its age ──────────────────────────────

def _state(value):
    import homeassistant.util.dt as dt_util
    s = Mock()
    s.state = str(value)
    s.attributes = {"unit_of_measurement": "%"}
    s.last_updated = s.last_reported = dt_util.utcnow()
    return s


def _reader(soc_state, clock):
    hass = MagicMock()
    hass.states = MagicMock()
    hass.states.get = lambda eid: _state(soc_state[0]) if eid == "sensor.soc" else None
    r = SensorReader(hass, {"battery_soc_sensor": "sensor.soc"})
    r._energy_dashboard_config = None
    r._now_monotonic = lambda: clock[0]
    # (#1284) The first level after a start counts once it has repeated.
    # Read it all but once here, so the test's own first read is the one
    # that counts (a dark start reads dark either way).
    for _ in range(BATTERY_SOC_STEP_CONFIRM_READS - 1):
        r.read_power()
    return r


class TestTheHoldCarriesItsAge:
    def test_the_dataclass_default_is_no_age(self):
        assert PowerReadings().battery_soc_stale_s is None

    def test_a_fresh_read_has_no_age(self):
        soc, clock = ["78"], [1000.0]
        p = _reader(soc, clock).read_power()
        assert p.battery_soc == pytest.approx(78.0)
        assert p.battery_soc_unavailable is False
        assert p.battery_soc_stale_s is None

    def test_a_held_value_is_stamped_with_seconds_since_the_last_accepted_read(self):
        soc, clock = ["78"], [1000.0]
        r = _reader(soc, clock)
        r.read_power()
        soc[0] = "unavailable"
        clock[0] = 1030.0
        p = r.read_power()
        assert p.battery_soc == pytest.approx(78.0), "the hold itself is untouched"
        assert p.battery_soc_unavailable is True
        assert p.battery_soc_known is True
        assert p.battery_soc_stale_s == 30
        clock[0] = 1000.0 + SENSOR_DARK_READ_GRACE_S + 20
        p = r.read_power()
        assert p.battery_soc_stale_s == SENSOR_DARK_READ_GRACE_S + 20, (
            "the age keeps counting from the last ACCEPTED read, not from "
            "the previous dark cycle"
        )

    def test_the_next_accepted_read_resets_the_age(self):
        soc, clock = ["78"], [1000.0]
        r = _reader(soc, clock)
        r.read_power()
        soc[0] = "unavailable"
        clock[0] = 1100.0
        assert r.read_power().battery_soc_stale_s == 100
        soc[0] = "77"
        clock[0] = 1130.0
        p = r.read_power()
        assert p.battery_soc == pytest.approx(77.0)
        assert p.battery_soc_unavailable is False
        assert p.battery_soc_stale_s is None
        soc[0] = "unavailable"
        clock[0] = 1160.0
        assert r.read_power().battery_soc_stale_s == 30, (
            "a new outage is aged from the read that ended the previous one"
        )

    def test_never_read_has_no_age_and_is_not_known(self):
        """(#875) Before the first successful read there is nothing to hold,
        so there is nothing to age either."""
        soc, clock = ["unavailable"], [1000.0]
        r = _reader(soc, clock)
        clock[0] = 5000.0
        p = r.read_power()
        assert p.battery_soc_known is False
        assert p.battery_soc_unavailable is True
        assert p.battery_soc_stale_s is None

    def test_an_implausible_step_hold_ages_the_same_way(self):
        """(#902) A rejected level is held exactly like a dark read — and the
        age counts from the last ACCEPTED read, not from the last time the
        sensor answered."""
        soc, clock = ["93"], [1000.0]
        r = _reader(soc, clock)
        r.read_power()
        soc[0] = "0.0"
        clock[0] = 1045.0
        p = r.read_power()
        assert p.battery_soc == pytest.approx(93.0)
        assert p.battery_soc_unavailable is True
        assert p.battery_soc_stale_s == 45
