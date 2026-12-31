"""Tests for battery session tracking.

Verifies the charge/discharge session lifecycle, its energy and the
hysteresis-based session end detection. (#1522) The session's solar
share, cost and savings went with their sensors; the session stays for
its average power.
"""
from unittest.mock import patch
from datetime import timedelta

from custom_components.solar_energy_management.coordinator.types import (
    BatterySessionData,
    PowerReadings,
)


def _make_coordinator():
    """Create a minimal coordinator mock for battery session tracking."""
    from custom_components.solar_energy_management.coordinator.coordinator import SEMCoordinator

    with patch.object(SEMCoordinator, '__init__', return_value=None):
        coord = SEMCoordinator.__new__(SEMCoordinator)
        coord.config = {
            "update_interval": 10,
            "electricity_import_rate": 0.30,
        }
        # Post-#351 L1, energy accumulators integrate against the
        # actual update interval (DataUpdateCoordinator.update_interval)
        # not the requested one in config. Mirror config here.
        coord.update_interval = timedelta(seconds=10)
        coord._battery_session = BatterySessionData()
        coord._battery_session_idle_count = 0
        coord._battery_session_opposite_count = 0
        return coord


class TestBatterySessionStart:
    """Test session start conditions."""

    def test_charge_session_starts(self):
        """Charging above 50W starts a charge session."""
        coord = _make_coordinator()
        power = PowerReadings(battery_charge_power=500, battery_discharge_power=0)

        coord._update_battery_session_tracking(power)

        assert coord._battery_session.active is True
        assert coord._battery_session.session_type == "charge"
        assert coord._battery_session.start_time is not None

    def test_discharge_session_starts(self):
        """Discharging above 50W starts a discharge session."""
        coord = _make_coordinator()
        power = PowerReadings(battery_charge_power=0, battery_discharge_power=800)

        coord._update_battery_session_tracking(power)

        assert coord._battery_session.active is True
        assert coord._battery_session.session_type == "discharge"

    def test_no_session_below_threshold(self):
        """Power below 50W does not start a session."""
        coord = _make_coordinator()
        power = PowerReadings(battery_charge_power=30, battery_discharge_power=10)

        coord._update_battery_session_tracking(power)

        assert coord._battery_session.active is False
        assert coord._battery_session.session_type == "idle"


class TestBatterySessionEnd:
    """Test session end via hysteresis."""

    def test_session_ends_after_idle_window(self):
        """Session ends after 18 consecutive idle cycles (~3 min)."""
        coord = _make_coordinator()
        power_active = PowerReadings(battery_charge_power=500, battery_discharge_power=0)
        coord._update_battery_session_tracking(power_active)
        assert coord._battery_session.active is True

        # 18 idle cycles → ends
        power_idle = PowerReadings(battery_charge_power=0, battery_discharge_power=0)
        for _ in range(18):
            coord._update_battery_session_tracking(power_idle)

        assert coord._battery_session.active is False

    def test_session_survives_short_idle_gap(self):
        """A brief gap (well under the idle window) keeps the session
        alive — the sunset/cloud-transit case that produced the
        original "1 hour discharge → 2 min session" bug."""
        coord = _make_coordinator()
        power_active = PowerReadings(battery_charge_power=500, battery_discharge_power=0)
        coord._update_battery_session_tracking(power_active)

        # 5 idle cycles (~50 s) — well below the 18-cycle threshold
        power_idle = PowerReadings(battery_charge_power=0, battery_discharge_power=0)
        for _ in range(5):
            coord._update_battery_session_tracking(power_idle)

        assert coord._battery_session.active is True
        assert coord._battery_session_idle_count == 5

    def test_idle_counter_resets_on_active(self):
        """Idle counter resets when power returns above the dead-band."""
        coord = _make_coordinator()
        power_active = PowerReadings(battery_charge_power=500, battery_discharge_power=0)
        coord._update_battery_session_tracking(power_active)

        # 10 idle cycles (not enough to end — limit is 18)
        power_idle = PowerReadings(battery_charge_power=0, battery_discharge_power=0)
        for _ in range(10):
            coord._update_battery_session_tracking(power_idle)
        assert coord._battery_session_idle_count == 10

        # Power returns above the 200 W dead-band — counter resets
        coord._update_battery_session_tracking(power_active)
        assert coord._battery_session_idle_count == 0
        assert coord._battery_session.active is True

    def test_dead_band_idles_low_power(self):
        """Power below the 200 W dead-band counts as idle even though
        > 0, because that's the inverter's micro-rebalance regime."""
        coord = _make_coordinator()
        power_active = PowerReadings(battery_charge_power=500, battery_discharge_power=0)
        coord._update_battery_session_tracking(power_active)

        # 150 W is below the new 200 W dead-band.
        power_low = PowerReadings(battery_charge_power=150, battery_discharge_power=0)
        coord._update_battery_session_tracking(power_low)
        # Session still active, idle counter ticks up.
        assert coord._battery_session.active is True
        assert coord._battery_session_idle_count == 1


class TestBatterySessionDirectionChange:
    """Direction-change hysteresis — single-cycle blips don't end the
    session; sustained N-cycle reversal does (#405)."""

    def test_single_cycle_blip_does_not_end_session(self):
        """The user's screenshot scenario: a continuous discharge that
        gets a single cycle of +500 W charge during a sunset transient.
        Session must survive."""
        coord = _make_coordinator()
        power_discharge = PowerReadings(battery_charge_power=0, battery_discharge_power=1100)
        coord._update_battery_session_tracking(power_discharge)
        assert coord._battery_session.session_type == "discharge"

        # One cycle of charge (the transient).
        power_blip = PowerReadings(battery_charge_power=500, battery_discharge_power=0)
        coord._update_battery_session_tracking(power_blip)
        assert coord._battery_session.active is True
        assert coord._battery_session.session_type == "discharge"
        assert coord._battery_session_opposite_count == 1

        # Back to discharge — opposite counter resets.
        coord._update_battery_session_tracking(power_discharge)
        assert coord._battery_session.active is True
        assert coord._battery_session.session_type == "discharge"
        assert coord._battery_session_opposite_count == 0

    def test_sustained_opposite_direction_ends_session(self):
        """Three consecutive cycles of opposite direction = real flip.
        Old session ends, new one starts on the next active cycle."""
        coord = _make_coordinator()
        power_discharge = PowerReadings(battery_charge_power=0, battery_discharge_power=1100)
        coord._update_battery_session_tracking(power_discharge)
        assert coord._battery_session.session_type == "discharge"

        # 3 charge cycles in a row → flip after the third.
        power_charge = PowerReadings(battery_charge_power=500, battery_discharge_power=0)
        for _ in range(3):
            coord._update_battery_session_tracking(power_charge)

        # After 3 opposite cycles the old session ends + a new one
        # starts on the same cycle (next call), now as charge.
        coord._update_battery_session_tracking(power_charge)
        assert coord._battery_session.active is True
        assert coord._battery_session.session_type == "charge"


class TestBatterySessionRealWorld:
    """Real-world scenarios from the #405 investigation."""

    def test_steady_one_hour_discharge_keeps_one_session(self):
        """User's reported case: 1 hour of steady 1.1 kW discharge
        with no fluctuations should produce one continuous session."""
        coord = _make_coordinator()
        power = PowerReadings(battery_charge_power=0, battery_discharge_power=1100)

        # 1 hour at 10 s update interval = 360 cycles.
        for _ in range(360):
            coord._update_battery_session_tracking(power)

        assert coord._battery_session.active is True
        assert coord._battery_session.session_type == "discharge"
        # Energy: 1100 W × 3600 s / 3600 / 1000 = 1.1 kWh.
        assert abs(coord._battery_session.energy_kwh - 1.1) < 0.05

    def test_sunset_transient_keeps_session_alive(self):
        """Sunset: solar tails off, battery starts discharging, has
        occasional brief charge blips during inverter rebalance.
        Session should remain a single continuous session."""
        coord = _make_coordinator()
        power_discharge = PowerReadings(battery_charge_power=0, battery_discharge_power=800)
        power_blip_charge = PowerReadings(battery_charge_power=300, battery_discharge_power=0)

        # 10 minutes of discharge
        for _ in range(60):
            coord._update_battery_session_tracking(power_discharge)

        # Single-cycle blip of charge (inverter rebalance)
        coord._update_battery_session_tracking(power_blip_charge)

        # 10 more minutes of discharge
        for _ in range(60):
            coord._update_battery_session_tracking(power_discharge)

        # One continuous session, never flipped.
        assert coord._battery_session.active is True
        assert coord._battery_session.session_type == "discharge"


class TestBatterySessionEnergyAccumulation:
    """The session's energy: what its average power is made of."""

    def test_charge_energy_accumulation(self):
        coord = _make_coordinator()
        power = PowerReadings(battery_charge_power=3600, battery_discharge_power=0)

        # 10 cycles × 10s interval = 100s
        for _ in range(10):
            coord._update_battery_session_tracking(power)

        # 3600W × 100s / 3600 / 1000 = 0.1 kWh total
        assert abs(coord._battery_session.energy_kwh - 0.1) < 0.01

    def test_discharge_energy_accumulation(self):
        coord = _make_coordinator()
        power = PowerReadings(battery_charge_power=0, battery_discharge_power=3600)

        for _ in range(10):
            coord._update_battery_session_tracking(power)

        assert abs(coord._battery_session.energy_kwh - 0.1) < 0.01


class TestBatterySessionToDict:
    """Test battery session data in SEMData.to_dict()."""

    def test_only_the_average_power_is_published(self):
        """(#1522) The one battery session figure a sensor still shows."""
        from custom_components.solar_energy_management.coordinator.types import SEMData

        data = SEMData()
        data.battery_session = BatterySessionData(
            active=True,
            session_type="charge",
            energy_kwh=1.5,
            duration_minutes=30.0,
            avg_power_w=3004.0,
        )

        result = data.to_dict()
        assert {k: v for k, v in result.items() if k.startswith("battery_session")} \
            == {"battery_session_avg_power": 3000}

    def test_idle_session_defaults(self):
        from custom_components.solar_energy_management.coordinator.types import SEMData

        assert SEMData().to_dict()["battery_session_avg_power"] == 0
