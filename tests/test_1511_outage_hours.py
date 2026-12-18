"""#1511 — after an outage, a new metered home read its house too high.

Until the predictor learns the house, the plan reads it as this month's home
kWh over the hours SEM booked (#1508). With grid meters, the home row is
their balance (#628), so it also holds what the meters counted while SEM was
down; the hours left that time out. A 6 h outage after 30 h read a 2 kW
house as 2.4 kW.

The time no cycle booked is now held, and added to the hours once the rows
show they hold its kWh: every counter read and home their balance at both
ends, the same day, no meter started again, no counter Home Assistant
computes across a restart, and PV with no counter only while the sun stayed
down. Otherwise it is dropped, and the hours stay the cycles booked, as the
kWh do (class 156, round 3).
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from homeassistant.core import CoreState

from custom_components.solar_energy_management.analytics.consumption_predictor import (
    ConsumptionPredictor,
)
from custom_components.solar_energy_management.coordinator import (
    energy_calculator as ec,
    storage,
)
from custom_components.solar_energy_management.coordinator.ev_control import (
    EVControlMixin,
)
from custom_components.solar_energy_management.coordinator.types import (
    PowerReadings,
)
from custom_components.solar_energy_management.utils.time_manager import TimeManager

IMPORT = "sensor.p1_import_total"
IMPORT_2 = "sensor.p1_import_tariff_2"
SOLAR_2 = "sensor.inverter_2_total_yield"
EXPORT = "sensor.p1_export_total"
SOLAR = "sensor.inverter_total_yield"
T0 = datetime(2026, 12, 17, 0, 0, tzinfo=timezone.utc)
STEP = 100   # seconds between cycles, under the integrator's 120 s limit
RISE = "2026-12-18T07:40:00+00:00"
RISE_NEXT = "2026-12-19T07:41:00+00:00"   # the next rising once the sun is up


@pytest.fixture(autouse=True)
def _registry(monkeypatch):
    """Every counter is a meter's own unless a test says HA computes it."""
    from homeassistant.helpers import entity_registry as er
    computed = set()
    registry = SimpleNamespace(async_get=lambda eid: SimpleNamespace(
        platform="integration" if eid in computed else "dsmr"))
    monkeypatch.setattr(er, "async_get", lambda hass: registry)
    return computed


def _kwh(value):
    return SimpleNamespace(state=str(round(value, 6)),
                           attributes={"unit_of_measurement": "kWh"})


class Home:
    """A 2 kW house on the grid, a P1 meter's import (and export) counter
    running with it. A restart is a real JSON store round trip."""

    def __init__(self, freezer, *, solar_counter=False, pv_made=0.0):
        self.freezer = freezer
        self.states = {}
        self.hass = MagicMock()
        self.hass.state = CoreState.running
        self.hass.states.get = lambda eid: self.states.get(eid)
        self.hass.config.config_dir = "/config"
        self.imports = [IMPORT]
        self.solars = [SOLAR] if solar_counter else []
        self.pv_made = pv_made
        self.imp, self.exp, self.pv = 5000.0, 800.0, 9000.0
        self.dark = set()   # counters HA shows unavailable
        self.now = T0
        self.calc = self._new()

    def _new(self, state=None):
        calc = ec.EnergyCalculator({"update_interval": 10}, TimeManager(self.hass))
        # as at setup: the Energy Dashboard is read before the first refresh
        # restores the store
        calc.configure_meter_counters(
            self.hass, {"grid_import": list(self.imports),
                        "grid_export": [EXPORT]}, True)
        if self.solars:
            calc.configure_solar_counters(self.hass, list(self.solars), True)
        if state is not None:
            calc.restore_state(state)
        else:
            # the house rows follow the meters from the first day
            calc._midnight_ev_since = (T0 - timedelta(days=3)).date()
            if self.pv_made:
                calc._lifetime_accumulators["lifetime_solar"] = self.pv_made
        return calc

    def _show(self):
        for entity_id, value in ((IMPORT, self.imp), (EXPORT, self.exp),
                                 (SOLAR, self.pv), (IMPORT_2, 100.0),
                                 (SOLAR_2, 300.0)):
            self.states[entity_id] = (
                SimpleNamespace(state="unavailable", attributes={})
                if entity_id in self.dark else _kwh(value))

    def cycle(self, house_w=2000.0):
        self._show()
        self.freezer.move_to(self.now)
        p = PowerReadings(solar_power=0.0, grid_power=-house_w)
        p.calculate_derived()
        p.home_consumption_power = house_w
        return self.calc.calculate_energy(p)

    def run(self, hours, house_w=2000.0):
        end = self.now + timedelta(hours=hours)
        energy = self.cycle(house_w)
        while self.now < end:
            self.now = min(end, self.now + timedelta(seconds=STEP))
            self.imp += house_w * STEP / 3.6e6
            energy = self.cycle(house_w)
        return energy

    def down(self, hours, *, import_kwh=None, restart=True):
        """No cycle for ``hours``; the meter keeps counting the house."""
        if restart:
            self.calc = self._new(json.loads(json.dumps(self.calc.get_state())))
        self.now += timedelta(hours=hours)
        self.imp += 2.0 * hours if import_kwh is None else import_kwh

    def sun(self, up, rise=RISE, setting="2026-12-18T16:20:00+00:00"):
        self.states["sun.sun"] = SimpleNamespace(
            state="above_horizon" if up else "below_horizon",
            attributes={"next_rising": rise, "next_setting": setting})


def _hours(energy):
    return energy.monthly_hours


def _house_w(energy):
    return energy.monthly_home / energy.monthly_hours * 1000.0


def _plan_w(energy):
    """What the plan reads for the house while the predictor is cold."""
    host = SimpleNamespace(_predictor=ConsumptionPredictor(), config={})
    return EVControlMixin._expected_night_home_w(host, energy)


def _reported(home, **down):
    """30 h watched, 6 h down, an hour back — all on the 17th and 18th."""
    home.run(30)
    home.down(6, **down)
    return home.run(1)


# --------------------------------------------------------------------------
# The reported case
# --------------------------------------------------------------------------

@pytest.mark.unit
class TestTheReportedOutage:
    def test_a_6_h_outage_after_30_h_reads_the_2_kw_house(self, freezer):
        energy = _reported(Home(freezer))
        assert _hours(energy) == pytest.approx(37.0, abs=0.05)
        assert _house_w(energy) == pytest.approx(2000.0, abs=5.0)
        assert _plan_w(energy) == pytest.approx(2000.0, abs=5.0)

    def test_the_old_count_read_it_high(self, freezer):
        # the hours without the outage: what the plan read before
        energy = _reported(Home(freezer))
        assert energy.monthly_home / 31.0 * 1000.0 == pytest.approx(2387, abs=10)

    def test_a_skipped_stretch_in_one_run_counts_too(self, freezer):
        home = Home(freezer)
        home.run(30)
        home.down(0.5, restart=False)
        energy = home.run(1)
        assert _hours(energy) == pytest.approx(31.5, abs=0.05)
        assert _house_w(energy) == pytest.approx(2000.0, abs=5.0)

    def test_two_restarts_while_the_counters_load(self, freezer):
        # the first gap still waits when the second comes: both count
        home = Home(freezer)
        home.run(30)
        home.dark = {IMPORT}
        home.down(2)
        home.run(0.1)
        assert _hours(home.cycle()) == pytest.approx(30.1, abs=0.05)
        home.down(1)
        home.dark = set()
        energy = home.run(1)
        assert _hours(energy) == pytest.approx(34.1, abs=0.05)
        assert _house_w(energy) == pytest.approx(2000.0, abs=10.0)

    def test_a_short_restart_is_booked_live_as_before(self, freezer):
        home = Home(freezer)
        home.run(2)
        home.calc = home._new(json.loads(json.dumps(home.calc.get_state())))
        home.now += timedelta(seconds=60)
        home.imp += 2000.0 * 60 / 3.6e6
        energy = home.run(1)
        assert home.calc._hours_gap is None
        assert _hours(energy) == pytest.approx(3.0 + 1 / 60, abs=0.006)


# --------------------------------------------------------------------------
# The rows do not hold the outage's kWh: the hours stay the cycles booked
# --------------------------------------------------------------------------

@pytest.mark.unit
class TestRowsWithoutTheOutage:
    def test_a_meter_ha_computes_across_a_restart(self, freezer, _registry):
        _registry.add(IMPORT)
        energy = _reported(Home(freezer), import_kwh=0.0)   # flat while down
        assert _hours(energy) == pytest.approx(31.0, abs=0.05)
        assert _house_w(energy) == pytest.approx(2000.0, abs=5.0)

    def test_the_same_meter_counted_while_ha_ran(self, freezer, _registry):
        # a skipped stretch in one run: HA ran, its sum counted
        _registry.add(IMPORT)
        home = Home(freezer)
        home.run(30)
        home.down(0.5, restart=False)
        assert _hours(home.run(1)) == pytest.approx(31.5, abs=0.05)

    def test_a_meter_first_read_after_the_outage(self, freezer):
        # unavailable all morning: its row starts at its first read
        home = Home(freezer)
        home.run(24)
        home.dark = {IMPORT}
        home.run(6)
        home.down(6)
        home.dark = set()
        energy = home.run(1)
        assert _hours(energy) == pytest.approx(31.0, abs=0.05)

    def test_a_meter_that_started_again(self, freezer):
        home = Home(freezer)
        home.run(30)
        home.down(6)
        home.imp = 3.0   # the meter rebooted while SEM was down
        assert _hours(home.run(1)) == pytest.approx(31.0, abs=0.05)

    def test_a_new_day_began(self, freezer):
        home = Home(freezer)
        home.run(20)            # to 20:00 on the 17th
        home.down(6)            # back at 02:00 on the 18th
        energy = home.run(1)
        assert _hours(energy) == pytest.approx(21.0, abs=0.05)

    def test_counters_never_read_after_the_restart(self, freezer):
        home = Home(freezer)
        home.run(30)
        home.dark = {EXPORT}
        home.down(6)
        energy = home.run(0.4)
        assert home.calc._hours_gap is not None   # still waits
        energy = home.run(0.2)                    # 30 min since HA runs
        assert home.calc._hours_gap is None
        assert _hours(energy) == pytest.approx(30.6, abs=0.05)


@pytest.mark.unit
class TestSolar:
    def test_pv_with_no_counter_and_the_sun_down_all_along(self, freezer):
        home = Home(freezer, pv_made=500.0)
        home.sun(False)
        energy = _reported(home)
        assert _hours(energy) == pytest.approx(37.0, abs=0.05)

    def test_pv_with_no_counter_and_a_sunrise_inside(self, freezer):
        home = Home(freezer, pv_made=500.0)
        home.sun(False)
        home.run(30)
        home.down(6)
        home.sun(False, rise="2026-12-19T07:41:00+00:00")
        assert _hours(home.run(1)) == pytest.approx(31.0, abs=0.05)

    def test_a_solar_counter_read_at_both_ends(self, freezer):
        home = Home(freezer, solar_counter=True)
        home.sun(False)
        assert _hours(_reported(home)) == pytest.approx(37.0, abs=0.05)

    def test_a_solar_counter_not_read_at_the_start(self, freezer):
        # asleep at the start, a sunrise inside: its row may lack the sun
        home = Home(freezer, solar_counter=True)
        home.sun(False)
        home.dark = {SOLAR}
        home.run(30)
        home.down(6)
        home.dark = set()
        home.sun(True, rise=RISE_NEXT)
        assert _hours(home.run(1)) == pytest.approx(31.0, abs=0.05)


@pytest.mark.unit
class TestReview:
    """(review) Rows that add to the house must hold the outage's kWh."""

    def test_a_solar_step_kept_out_over_a_sunrise(self, freezer):
        # dark at the start, sun up at the end: #1187 keeps up to the
        # import out of the solar row, so it may lack the outage's sun
        home = Home(freezer, solar_counter=True)
        home.sun(False)
        home.run(30)                       # 06:00 on the 18th
        home.down(6, import_kwh=7.0)
        home.pv += 5.0
        home.sun(True, rise=RISE_NEXT)
        assert _hours(home.run(1)) == pytest.approx(31.0, abs=0.05)

    def test_a_solar_step_in_daylight_all_along(self, freezer):
        home = Home(freezer, solar_counter=True)
        home.sun(True, rise=RISE_NEXT)
        home.run(36)                       # 12:00 on the 18th
        home.down(2, import_kwh=1.0)
        home.pv += 3.0
        energy = home.run(1)
        assert _hours(energy) == pytest.approx(39.0, abs=0.05)
        assert _house_w(energy) == pytest.approx(2000.0, abs=5.0)

    def test_a_solar_counter_that_went_back(self, freezer):
        home = Home(freezer, solar_counter=True)
        home.sun(True, rise=RISE_NEXT)
        home.run(36)
        home.down(2, import_kwh=1.0)
        home.pv = 2.0                      # the inverter started again
        assert _hours(home.run(1)) == pytest.approx(37.0, abs=0.05)

    def test_a_stale_first_read_over_a_sunset(self, freezer):
        # (review 2) down 12:00-20:00: the counter first shows its noon
        # value again; the afternoon's 6 kWh come 3 min later, in the dark,
        # and are not credited (#681)
        home = Home(freezer, solar_counter=True)
        home.sun(True, rise=RISE_NEXT)
        home.run(36)                       # 12:00 on the 18th
        home.down(8, import_kwh=10.0)
        home.sun(False, rise=RISE_NEXT, setting="2026-12-19T16:21:00+00:00")
        home.run(0.05)
        home.pv += 6.0
        assert _hours(home.run(1)) == pytest.approx(37.05, abs=0.05)

    def test_no_sun_entity_at_the_start(self, freezer):
        # (review 2) no sunset known at the start: the step read in the
        # dark is not credited, so the row may lack the day's sun
        home = Home(freezer, solar_counter=True)
        home.run(36)
        home.down(8, import_kwh=10.0)
        home.pv += 6.0
        home.sun(False, rise=RISE_NEXT, setting="2026-12-19T16:21:00+00:00")
        assert _hours(home.run(1)) == pytest.approx(37.0, abs=0.05)

    def test_an_inverter_asleep_all_night(self, freezer):
        # its counter unavailable at night: no sun to hold, the time counts
        home = Home(freezer, solar_counter=True)
        home.sun(False)
        home.dark = {SOLAR}
        assert _hours(_reported(home)) == pytest.approx(37.0, abs=0.05)

    def test_a_battery_with_no_discharge_counter(self, freezer):
        home = Home(freezer)
        home.calc._lifetime_accumulators["lifetime_battery_discharge"] = 40.0
        assert _hours(_reported(home)) == pytest.approx(31.0, abs=0.05)

    def test_a_meter_set_changed_over_a_restart(self, freezer):
        home = Home(freezer)
        home.imports = [IMPORT, IMPORT_2]
        home.calc = home._new()
        home.run(30)
        home.imports = [IMPORT]            # tariff 2 removed while down
        home.down(6)
        assert _hours(home.run(1)) == pytest.approx(31.0, abs=0.05)

    def test_a_solar_set_changed_over_a_restart(self, freezer):
        home = Home(freezer, solar_counter=True)
        home.sun(True, rise=RISE_NEXT)
        home.run(36)
        home.solars = [SOLAR, SOLAR_2]
        home.down(2, import_kwh=1.0)
        home.pv += 3.0
        assert _hours(home.run(1)) == pytest.approx(37.0, abs=0.05)

    def test_the_sun_entity_loads_late_after_a_restart(self, freezer):
        home = Home(freezer, pv_made=500.0)
        home.sun(False)
        home.run(30)
        sun = home.states.pop("sun.sun")
        home.down(6)
        home.run(0.1)
        assert home.calc._hours_gap is not None   # waits for the sun
        home.states["sun.sun"] = sun
        energy = home.run(1)
        assert _hours(energy) == pytest.approx(37.1, abs=0.05)
        assert _house_w(energy) == pytest.approx(2000.0, abs=5.0)

    def test_the_sun_entity_never_loads(self, freezer):
        home = Home(freezer, pv_made=500.0)
        home.sun(False)
        home.run(30)
        del home.states["sun.sun"]
        home.down(6)
        energy = home.run(1)
        assert home.calc._hours_gap is None
        assert _hours(energy) == pytest.approx(31.0, abs=0.05)


# --------------------------------------------------------------------------
# The store
# --------------------------------------------------------------------------

@pytest.mark.unit
class TestTheStore:
    def test_the_key_is_kept(self):
        assert "outage_hours" in storage.CALCULATOR_STATE_KEYS

    def test_a_held_gap_survives_a_restart(self, freezer):
        home = Home(freezer)
        home.run(30)
        home.dark = {IMPORT}
        home.down(2)
        home.run(0.1)
        state = json.loads(json.dumps(home.calc.get_state()))
        gap = state["outage_hours"]["gap"]
        assert gap["hours"] == pytest.approx(2.0, abs=0.01)
        assert isinstance(gap["hours"], float) and gap["full"] is True
        fresh = home._new(state)
        assert fresh._hours_gap == home.calc._hours_gap
        assert fresh._hours_mark == home.calc._hours_mark

    def test_a_mark_with_no_sun_key_reads_back(self, freezer):
        # (review) a missing optional key must not stop the restore
        home = Home(freezer)
        home.run(1)
        state = json.loads(json.dumps(home.calc.get_state()))
        del state["outage_hours"]["mark"]["rise"]
        del state["outage_hours"]["mark"]["solar"]
        fresh = home._new(state)
        assert fresh._hours_mark["rise"] is None
        assert fresh._hours_mark["solar"] == []
        assert fresh._hours_mark["full"] is True

    @pytest.mark.parametrize("junk", [
        "x", {"mark": 1, "gap": []},
        {"gap": {"day": "2026-12-18", "run": "r", "full": True, "rise": None,
                 "base": {}, "hours": float("nan")}},
        {"gap": {"day": "2026-12-18", "run": "r", "full": True, "rise": None,
                 "base": {}, "hours": 1e308}},
        {"gap": {"day": "2026-12-18", "run": "r", "full": True, "rise": None,
                 "base": {"grid_import": {IMPORT: "x"}}, "hours": 1.0}},
        {"mark": {"day": "2026-12-18", "run": "r", "full": "yes", "base": {}}},
    ])
    def test_a_damaged_record_is_dropped(self, freezer, junk):
        home = Home(freezer)
        home.run(1)
        state = home.calc.get_state()
        state["outage_hours"] = junk
        fresh = home._new(state)
        assert fresh._hours_gap is None
        assert fresh._hours_mark is None
