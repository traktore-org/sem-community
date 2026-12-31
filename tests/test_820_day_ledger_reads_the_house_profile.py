"""#820 — a day ledger reads the HOUSE PROFILE, not a flat night draw.

``build_day_slots`` computes ``surplus = solar - home_w_at(t)``. A day
ledger once passed the average OVERNIGHT draw, held constant across the
whole day, so the evening was modelled as a sleeping house against a
setting sun.

One profile, every day-ledger consumer: ``_day_home_w_at()``. (Charge
pacing, which this was found on, was removed in #1529.)
"""
from __future__ import annotations

from custom_components.solar_energy_management.tests._coordinator_source import coordinator_source  # (#1463)

from datetime import datetime, timedelta

import pytest

NOW = datetime(2026, 9, 3, 12, 0)


@pytest.mark.unit
class TestOneProfileForEveryDayLedger:
    """``_day_home_w_at`` is THE accessor — the night packer's closure,
    promoted so the previews read the same house."""

    def _coord(self, hourly=None, flat=500.0):
        from unittest.mock import MagicMock
        from custom_components.solar_energy_management.coordinator.coordinator import (
            SEMCoordinator,
        )
        c = SEMCoordinator.__new__(SEMCoordinator)
        if hourly is None:
            c._predictor = None
        else:
            pred = MagicMock()
            pred.predict_consumption_24h.return_value = hourly
            c._predictor = pred
        c._expected_night_home_w = lambda energy=None, **kw: flat
        return c

    def test_the_profile_wins_when_trained(self):
        c = self._coord(hourly=[100.0 + 100 * i for i in range(24)])
        at = c._day_home_w_at(NOW)
        assert at(NOW) == pytest.approx(100.0)
        assert at(NOW + timedelta(hours=3)) == pytest.approx(400.0)

    def test_a_zero_hour_is_a_data_gap_not_a_sleeping_house(self):
        hourly = [0.0] * 24
        c = self._coord(hourly=hourly, flat=500.0)
        assert c._day_home_w_at(NOW)(NOW) == pytest.approx(500.0)

    def test_no_predictor_falls_back_flat(self):
        c = self._coord(hourly=None, flat=500.0)
        assert c._day_home_w_at(NOW)(NOW + timedelta(hours=5)) == pytest.approx(500.0)

    def test_beyond_the_horizon_falls_back_flat(self):
        c = self._coord(hourly=[250.0] * 24, flat=500.0)
        assert c._day_home_w_at(NOW)(NOW + timedelta(hours=30)) == pytest.approx(500.0)

    def test_every_day_ledger_site_uses_it(self):
        """Structural: no site may hand a day ledger a constant house."""
        src = coordinator_source()
        assert "home_w_at=lambda t: flat_home" not in src, (
            "a flat night draw is not a day profile (#820)"
        )
        assert src.count("_day_home_w_at(") >= 4
