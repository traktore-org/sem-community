"""#1468 — a one-reading dip of the inverter total is not a double count.

PROD, 05.12.2026: the Huawei inverter's own total (``Wirkleistung`` and
``Eingangsleistung`` alike) read low for ONE poll — 26 W, 196 W, 0 W — while
the string voltages and currents of that same poll stayed where they were.
SEM's 10 s cycle saw each dip for one or two cycles, and the health check
warned "a string is double-counted" every time, which also holds the PROD
stage of the release ladder.

The check compares two sensors that are not read together; one reading of
that compare says nothing. A string counted twice reads double on EVERY
reading while the sun is up, so the warning now waits until the over-count
has held for ``_STRING_OVERCOUNT_CYCLES`` readings in a row. A total with no
number (every read dark) is no reading at all: the count neither moves nor
starts again. A unit held through a short outage counts in the total, as SEM
shows it.
"""
from __future__ import annotations

import logging

import pytest

from custom_components.solar_energy_management.coordinator.flow_calculator import (
    FlowCalculator,
)
from custom_components.solar_energy_management.coordinator.health_check import (
    HealthCheck,
)
from custom_components.solar_energy_management.coordinator.types import (
    PowerReadings,
)

_N = HealthCheck._STRING_OVERCOUNT_CYCLES


def _cycle(total, pv1, pv2, dark=False, held=None, pv3=None,
           dark_strings=()) -> PowerReadings:
    """One SEM cycle, through the real derivation and flow calculation.

    The strings as ``SensorReader._read_pv_strings`` leaves them: a dark
    string reads the reader's 0.0 and is marked not read."""
    p = PowerReadings()
    p.solar_power = float(total)
    p.grid_power = -250.0  # importing, as PROD was that morning
    p.battery_power = 0.0
    watts = {"pv1": pv1, "pv2": pv2}
    if pv3 is not None:
        watts["pv3"] = pv3
    for sid, w in watts.items():
        lit = sid not in dark_strings
        p.solar_power_per_string[sid] = float(w) if lit else 0.0
        p.solar_power_per_string_read[sid] = lit
    p.solar_power_unavailable = dark
    if held is not None:
        p.held_w = {"solar": float(held)}
    p.calculate_derived()
    return p


def _run(hc: HealthCheck, p: PowerReadings) -> list[str]:
    flows = FlowCalculator.calculate_power_flows(p)
    return [v for v in hc.run_all_checks(p, flows=flows) if "PV strings" in v]


def _band(total: float) -> float:
    return max(100.0, 0.10 * total)


# The three PROD dips of 05.12.2026, as SEM read them (HA history, UTC):
# strings are V × I of the same poll, the total is ``inverter_wirkleistung``.
_PROD = [
    # 08:54 — pv1 current read 0.0 for that poll; total 26 W for two cycles
    ("08:54", (256, 375.2 * 0.32, 720.3 * 0.22), (26, 0.0, 724.5 * 0.22), 2),
    # 09:10 — 196 W for two cycles, strings unchanged
    ("09:10", (297, 403.2 * 0.35, 740.3 * 0.25), (196, 399.2 * 0.35, 736.3 * 0.25), 2),
    # 10:34 — 0 W (a number, not unavailable) for one cycle
    ("10:34", (485, 415.4 * 0.49, 734.4 * 0.42), (0, 415.4 * 0.49, 732.3 * 0.42), 1),
]


@pytest.mark.unit
class TestADipIsNotADoubleCount:

    def test_the_prod_dips_were_over_the_band(self):
        """The fixture is not vacuous: each dip reading is over the band,
        so the old one-reading rule fired on it (the PROD warnings)."""
        for _, normal, dip, _ in _PROD:
            total, pv1, pv2 = normal
            assert pv1 + pv2 <= total + _band(total)
            total, pv1, pv2 = dip
            assert pv1 + pv2 > total + _band(total)

    def test_the_prod_morning_is_quiet(self, caplog):
        hc = HealthCheck()
        caplog.set_level(logging.WARNING)
        for _, normal, dip, cycles in _PROD:
            for _ in range(10):
                assert _run(hc, _cycle(*normal)) == []
            for _ in range(cycles):
                assert _run(hc, _cycle(*dip)) == []
            for _ in range(10):
                assert _run(hc, _cycle(*normal)) == []
        assert "PV strings" not in caplog.text

    def test_dips_one_reading_apart_do_not_add_up(self):
        """A good reading between two dips starts the count again."""
        hc = HealthCheck()
        for _ in range(_N * 3):
            assert _run(hc, _cycle(0, 300, 200)) == []
            assert _run(hc, _cycle(480, 300, 200)) == []


@pytest.mark.unit
class TestALastingDoubleCountStillShows:

    def test_a_string_counted_twice_fires_once_it_lasts(self):
        hc = HealthCheck()
        for _ in range(_N - 1):
            assert _run(hc, _cycle(2600, 2500, 2500)) == []
        out = _run(hc, _cycle(2600, 2500, 2500))
        assert len(out) == 1
        assert "pv1=2500W" in out[0] and "pv2=2500W" in out[0]
        assert f"{_N} readings in a row" in out[0]
        # …and on every reading after that while it lasts
        assert _run(hc, _cycle(2600, 2500, 2500))

    def test_a_good_reading_starts_the_count_again(self):
        hc = HealthCheck()
        for _ in range(_N - 1):
            assert _run(hc, _cycle(2600, 2500, 2500)) == []
        assert _run(hc, _cycle(5000, 2500, 2500)) == []
        for _ in range(_N - 1):
            assert _run(hc, _cycle(2600, 2500, 2500)) == []
        assert _run(hc, _cycle(2600, 2500, 2500))

    def test_the_fault_clearing_clears_the_warning(self):
        hc = HealthCheck()
        for _ in range(_N):
            _run(hc, _cycle(2600, 2500, 2500))
        assert _run(hc, _cycle(2600, 2500, 2500))
        assert _run(hc, _cycle(2600, 1300, 1300)) == []
        assert hc.last_violations == []


@pytest.mark.unit
class TestADarkTotalIsNoReading:

    def test_strings_against_a_dark_total_stay_quiet(self):
        """Every total read dark: its 0.0 is the reader's fallback."""
        hc = HealthCheck()
        for _ in range(_N * 3):
            assert _run(hc, _cycle(0, 300, 200, dark=True)) == []

    def test_a_dark_reading_neither_counts_nor_starts_again(self):
        hc = HealthCheck()
        for _ in range(_N - 10):
            assert _run(hc, _cycle(2600, 2500, 2500)) == []
        for _ in range(_N * 2):
            assert _run(hc, _cycle(0, 2500, 2500, dark=True)) == []
        for _ in range(9):
            assert _run(hc, _cycle(2600, 2500, 2500)) == []
        assert _run(hc, _cycle(2600, 2500, 2500))

    def test_a_held_unit_counts_in_the_total(self):
        """One inverter of two dark inside its hold: the total SEM shows
        holds its last watts, and its strings still read."""
        hc = HealthCheck()
        for _ in range(_N * 2):
            assert _run(hc, _cycle(1000, 1200, 1300, held=1500)) == []

    def test_the_band_is_taken_from_the_shown_total(self):
        """10 % of the shown 2500 W is 250 W: 2700 W of strings is inside.
        Taken from the raw 1000 W it would be 100 W, and over."""
        hc = HealthCheck()
        for _ in range(_N * 2):
            assert _run(hc, _cycle(1000, 1350, 1350, held=1500)) == []


@pytest.mark.unit
class TestADarkStringIsAFloor:
    """A dark string reads 0.0, so the sum is only a floor."""

    def test_a_duplicate_whose_sensor_blinks_still_fires(self):
        """pv3 reads pv1's sensor: when that sensor is dark both read 0.0
        and the sum falls inside the band. That reading says nothing, so
        the count waits for the next one instead of starting again."""
        hc = HealthCheck()
        fired = []
        for i in range(_N + _N // 10):
            if i % 10 == 9:
                out = _run(hc, _cycle(3100, 2000, 1000, pv3=2000,
                                      dark_strings=("pv1", "pv3")))
            else:
                out = _run(hc, _cycle(3100, 2000, 1000, pv3=2000))
            fired.append(bool(out))
        assert not any(fired[:-1]) and fired[-1]

    def test_over_the_band_with_a_dark_string_counts(self):
        """Even with pv1 at the reader's 0.0 the rest is over the total."""
        hc = HealthCheck()
        for _ in range(_N - 1):
            assert _run(hc, _cycle(2600, 0, 2500, pv3=2500,
                                   dark_strings=("pv1",))) == []
        assert _run(hc, _cycle(2600, 0, 2500, pv3=2500, dark_strings=("pv1",)))

    def test_with_every_string_read_a_good_reading_starts_again(self):
        hc = HealthCheck()
        for _ in range(_N - 1):
            _run(hc, _cycle(2600, 2500, 2500))
        assert _run(hc, _cycle(2600, 1300, 1300)) == []
        assert _run(hc, _cycle(2600, 2500, 2500)) == []
