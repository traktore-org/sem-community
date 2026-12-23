"""(#1517) A battery set up per direction in the Energy dashboard.

Since Home Assistant 2026.12 a battery can be measured per direction:
energy from the grid, from solar, to the home and to the grid
(``stat_energy_from_grid`` …), instead of one counter in and one out
(``stat_energy_to`` / ``stat_energy_from``). SEM read only the totals, so a
battery set up the new way had no charge or discharge counter: its daily
kWh came from adding up power and no longer matched the Energy dashboard.

Now charge = from grid + from solar and discharge = to home + to grid; a
missing direction is 0, as in Home Assistant. A battery set up with totals
reads as before.
"""
from __future__ import annotations

from datetime import date
from unittest.mock import MagicMock

import pytest
from freezegun import freeze_time

from custom_components.solar_energy_management import ha_energy_reader as r
from custom_components.solar_energy_management.coordinator.energy_calculator import (
    EnergyCalculator,
)
from custom_components.solar_energy_management.coordinator.flow_calculator import (
    FlowCalculator,
)
from custom_components.solar_energy_management.coordinator.types import PowerReadings
from custom_components.solar_energy_management.utils.time_manager import TimeManager

GRID = {"type": "grid", "stat_energy_from": "sensor.imp",
        "stat_energy_to": "sensor.exp", "stat_rate": "sensor.grid_w"}
SOLAR = {"type": "solar", "stat_energy_from": "sensor.pv_kwh", "stat_rate": "sensor.pv_w"}
PER_DIRECTION = {
    "type": "battery",
    "stat_energy_from_grid": "sensor.bat_from_grid",
    "stat_energy_from_solar": "sensor.bat_from_solar",
    "stat_energy_to_home": "sensor.bat_to_home",
    "stat_energy_to_grid": "sensor.bat_to_grid",
    # HA's own combined sensor, made from the per-direction power choices
    "stat_rate": "sensor.energy_battery_power",
    "power_config": {"stat_rate_from_grid": "sensor.bat_from_grid_w",
                     "stat_rate_to_home": "sensor.bat_to_home_w"},
    "stat_soc": "sensor.bat_soc",
}
TOTALS = {"type": "battery", "stat_energy_from": "sensor.bat_out",
          "stat_energy_to": "sensor.bat_in", "stat_rate": "sensor.bat_w",
          "stat_soc": "sensor.bat_soc"}


def _parse(*batteries):
    hass = MagicMock()
    hass.states.get.return_value = None
    prefs = {"energy_sources": [GRID, SOLAR, *batteries], "device_consumption": []}
    return r._parse_prefs(hass, prefs, quiet=True)


class TestTheReader:
    def test_the_four_directions_are_the_counters(self):
        ed = _parse(PER_DIRECTION)
        assert r.energy_counters(ed, "battery_charge") == [
            "sensor.bat_from_grid", "sensor.bat_from_solar"]
        assert r.energy_counters(ed, "battery_discharge") == [
            "sensor.bat_to_home", "sensor.bat_to_grid"]
        assert ed.has_battery is True
        assert ed.battery_power == "sensor.energy_battery_power"
        assert ed.battery_soc == "sensor.bat_soc"

    def test_the_first_part_stands_for_the_battery(self):
        """Where one counter is asked for (its device): the first part."""
        ed = _parse(PER_DIRECTION)
        assert ed.battery_charge_energy == "sensor.bat_from_grid"
        assert ed.battery_discharge_energy == "sensor.bat_to_home"

    def test_a_missing_direction_is_zero(self):
        """A battery that never charges from the grid nor feeds it."""
        src = {k: v for k, v in PER_DIRECTION.items()
               if k not in ("stat_energy_from_grid", "stat_energy_to_grid")}
        ed = _parse(src)
        assert r.energy_counters(ed, "battery_charge") == ["sensor.bat_from_solar"]
        assert r.energy_counters(ed, "battery_discharge") == ["sensor.bat_to_home"]
        assert r.unit_energy_counters(ed, "sensor.energy_battery_power") == (
            "sensor.bat_from_solar", "sensor.bat_to_home")

    def test_a_side_in_parts_is_owned_by_its_first_part(self):
        """Review: with no own counter the sign check never ran. A part
        moves only with its own direction, so it never votes wrong."""
        ed = _parse(PER_DIRECTION)
        assert r.unit_energy_counters(ed, "sensor.energy_battery_power") == (
            "sensor.bat_from_grid", "sensor.bat_to_home")

    def test_totals_read_as_before(self):
        ed = _parse(TOTALS)
        assert r.energy_counters(ed, "battery_charge") == ["sensor.bat_in"]
        assert r.energy_counters(ed, "battery_discharge") == ["sensor.bat_out"]
        assert r.unit_energy_counters(ed, "sensor.bat_w") == ("sensor.bat_in", "sensor.bat_out")

    def test_totals_win_when_both_are_there(self):
        ed = _parse({**PER_DIRECTION, "stat_energy_to": "sensor.bat_in",
                     "stat_energy_from": "sensor.bat_out"})
        assert r.energy_counters(ed, "battery_charge") == ["sensor.bat_in"]
        assert r.energy_counters(ed, "battery_discharge") == ["sensor.bat_out"]

    def test_two_batteries_one_per_direction_one_in_total(self):
        second = {**TOTALS, "stat_rate": "sensor.bat2_w", "stat_soc": "sensor.bat2_soc"}
        ed = _parse(PER_DIRECTION, second)
        assert r.energy_counters(ed, "battery_charge") == [
            "sensor.bat_from_grid", "sensor.bat_from_solar", "sensor.bat_in"]
        assert r.unit_energy_counters(ed, "sensor.bat2_w") == ("sensor.bat_in", "sensor.bat_out")

    def test_no_power_at_all_still_names_its_counters(self):
        """The derive looks for a power sensor on the battery's device."""
        src = {k: v for k, v in PER_DIRECTION.items() if k not in ("stat_rate", "power_config")}
        ed = _parse(src)
        assert ed.battery_energy_only == [("sensor.bat_from_grid", "sensor.bat_to_home")]
        assert r.energy_counters(ed, "battery_charge") == [
            "sensor.bat_from_grid", "sensor.bat_from_solar"]

    def test_the_keys_are_home_assistants(self):
        """Pinned against HA's own list, where the plugin ships it."""
        try:
            from homeassistant.components.energy.const import (
                BATTERY_CHARGE_DIRECTIONS, BATTERY_DISCHARGE_DIRECTIONS,
            )
        except ImportError:
            pytest.skip("this Home Assistant has no per-direction battery yet")
        assert r.BATTERY_CHARGE_PARTS == tuple(e for e, _p in BATTERY_CHARGE_DIRECTIONS)
        assert r.BATTERY_DISCHARGE_PARTS == tuple(e for e, _p in BATTERY_DISCHARGE_DIRECTIONS)


# ── the day's battery rows add the parts up ─────────────────────────────────

DAY = date(2026, 12, 22)
STEP_S = 60


def _calc(counter: dict, mapping: dict) -> EnergyCalculator:
    def _get(entity_id):
        if entity_id not in counter:
            return None
        state = MagicMock()
        state.state = str(counter[entity_id])
        state.attributes = {"unit_of_measurement": "kWh"}
        return state
    hass = MagicMock()
    hass.states.get = _get
    calc = EnergyCalculator({"update_interval": STEP_S, "battery_capacity_kwh": 20.0,
                             "system_size_kwp": 10.0}, TimeManager(hass))
    calc._import_rate = 0.30
    calc.configure_meter_counters(hass, mapping, True)
    return calc


def _cycle(calc, power):
    calc._last_update = None
    return calc.calculate_energy(power, FlowCalculator().calculate_power_flows(power))


def _charge_day(battery, counter, step):
    """The day's charge row after ``step`` moves the counters by kWh."""
    ed = _parse(battery)
    mapping = {c: r.energy_counters(ed, c) for c in ("battery_charge", "battery_discharge")}
    calc = _calc(counter, mapping)
    power = PowerReadings(solar_power=3000.0, battery_power=1500.0, grid_power=1000.0)
    power.calculate_derived()
    power.home_consumption_power = 500.0
    _cycle(calc, power)                                  # the start reads
    for entity, kwh in step.items():
        counter[entity] += kwh
    for _ in range(3):
        _cycle(calc, power)
    return calc._daily_accumulators.get(f"battery_charge_{DAY}", 0.0)


@freeze_time("2026-12-22 12:00:00")
def test_the_day_adds_both_charge_parts():
    """0.4 kWh from the grid and 0.6 from the sun read as the same day as
    one total counter that moved by 1.0 — not as 0.4 alone."""
    per_dir = _charge_day(
        PER_DIRECTION,
        {"sensor.bat_from_grid": 100.0, "sensor.bat_from_solar": 200.0,
         "sensor.bat_to_home": 50.0, "sensor.bat_to_grid": 10.0},
        {"sensor.bat_from_grid": 0.4, "sensor.bat_from_solar": 0.6})
    total = _charge_day(TOTALS, {"sensor.bat_in": 300.0, "sensor.bat_out": 60.0},
                        {"sensor.bat_in": 1.0})
    grid_only = _charge_day(
        {k: v for k, v in PER_DIRECTION.items() if k != "stat_energy_from_solar"},
        {"sensor.bat_from_grid": 100.0, "sensor.bat_to_home": 50.0,
         "sensor.bat_to_grid": 10.0},
        {"sensor.bat_from_grid": 0.4})
    assert per_dir == pytest.approx(total, abs=1e-6)
    assert per_dir > grid_only + 0.5


# ── the battery's sign is learned (review) ─────────────────────────────────

def test_the_sign_of_hass_combined_sensor_is_known():
    """HA's combined battery sensor reads + when discharging; SEM holds +
    as charging. The battery discharges to the home at 1500 W. (#1525) Home
    Assistant builds that sensor itself, so its direction is known: SEM
    turns it from the first read and learns nothing — before #1517 it had
    no counter and read the discharge as a charge for good; until #1525 it
    read it wrong until the counters had voted."""
    from custom_components.solar_energy_management.coordinator.sensor_reader import (
        SensorReader,
    )
    ed = _parse(PER_DIRECTION)
    kwh = {e: 100.0 for e in ("sensor.bat_from_grid", "sensor.bat_from_solar",
                              "sensor.bat_to_home", "sensor.bat_to_grid")}

    def _state(value, unit):
        return MagicMock(state=str(value), attributes={"unit_of_measurement": unit})
    watts = {"sensor.pv_w": 0, "sensor.grid_w": 0, "sensor.energy_battery_power": 1500,
             "sensor.bat_soc": 60}

    def _get(eid):
        if eid in kwh:
            return _state(kwh[eid], "kWh")
        if eid in watts:
            return _state(watts[eid], "%" if eid.endswith("soc") else "W")
        return None
    hass = MagicMock()
    hass.states.get = _get
    hass.states.async_all = MagicMock(return_value=[])
    reader = SensorReader(hass, {})
    reader.set_energy_dashboard_config(ed)
    reader._sign_vote_warmup = 0
    first = reader.read_power()
    assert first.battery_power == -1500.0, "right from the first read"
    p = None
    for _ in range(8):
        p = reader.read_power()
        kwh["sensor.bat_to_home"] += 0.1          # it really discharges
    assert reader.battery_sign_from() == "declared"
    assert not any(reader._battery_sign_detected.values()), "nothing is learned"
    assert p.battery_power == -1500.0, "a discharge reads as one (SEM: − = discharge)"
