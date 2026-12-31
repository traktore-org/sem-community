"""Integration tests for the full sensor pipeline.

Tests the complete chain for ALL supported hardware patterns:
1. Grid power: combined vs split vs solar-only (6 sign convention patterns)
2. EV charger: service vs number entity, kW vs W units
3. Energy balance: validates balance holds for every configuration

These tests verify that components work TOGETHER, not just in isolation.
The Growatt issue (#129) exposed that unit tests pass individually but
the full pipeline was never tested.
"""
import pytest
from unittest.mock import MagicMock, AsyncMock, patch

from custom_components.solar_energy_management.consts.core import (
    BATTERY_SOC_STEP_CONFIRM_READS,
)
from custom_components.solar_energy_management.coordinator.sensor_reader import (
    SensorReader,
)


def _state(value, unit="W", device_class=None, state_class="measurement"):
    """Create a mock HA state.

    (#911) Real meters publish ``state_class: measurement``; the fixture
    carries it by default so the discovery filter that now requires it sees
    these the way it sees a DSMR/Growatt entity. Pass ``state_class=None``
    to model a forecast/estimate entity, which has none.
    """
    s = MagicMock()
    s.state = str(value)
    s.entity_id = f"sensor.mock_{id(s)}"
    s.attributes = {"unit_of_measurement": unit}
    if device_class:
        s.attributes["device_class"] = device_class
    if state_class:
        s.attributes["state_class"] = state_class
    return s


def _make_energy_dashboard_config(
    solar_power="sensor.inverter_power",
    grid_import_power=None,
    grid_import_energy="sensor.grid_import_total",
    grid_export_energy="sensor.grid_export_total",
    battery_power="sensor.battery_power",
    battery_charge_energy="sensor.battery_charge_total",
    battery_discharge_energy="sensor.battery_discharge_total",
    solar_power_list=None,
    grid_power_list=None,
    battery_power_list=None,
):
    """Create a mock Energy Dashboard config."""
    ed = MagicMock()
    ed.solar_power = solar_power
    ed.solar_power_list = solar_power_list or ([solar_power] if solar_power else [])
    ed.grid_import_power = grid_import_power
    ed.grid_power_list = grid_power_list or ([grid_import_power] if grid_import_power else [])
    ed.grid_import_energy = grid_import_energy
    ed.grid_export_energy = grid_export_energy
    ed.grid_import_energy_list = [grid_import_energy] if grid_import_energy else []
    ed.grid_export_energy_list = [grid_export_energy] if grid_export_energy else []
    ed.battery_power = battery_power
    ed.battery_power_list = battery_power_list or ([battery_power] if battery_power else [])
    ed.battery_charge_energy = battery_charge_energy
    ed.battery_discharge_energy = battery_discharge_energy
    # #551 — mock fidelity: a bare MagicMock auto-attr is TRUTHY, which would
    # silently negate battery power (battery_power_inverted) or hijack the
    # read path (battery_power_from). Pin the dataclass defaults explicitly.
    ed.battery_power_from = None
    ed.battery_power_to = None
    ed.battery_power_inverted = False
    ed.battery_soc = None
    ed.battery_soc_list = []
    ed.battery_power_pairs = []
    ed.grid_power_from = None
    ed.grid_power_to = None
    ed.ev_power = None
    ed.has_solar = bool(solar_power)
    ed.has_grid = bool(grid_import_energy or grid_import_power or grid_power_list)
    ed.has_battery = bool(battery_power)
    ed.has_ev = False
    return ed


def _settled_read(reader):
    """(#1284) The first SOC after a start counts once it has repeated."""
    for _ in range(BATTERY_SOC_STEP_CONFIRM_READS - 1):
        reader.read_power()
    return reader.read_power()


def _make_reader_with_states(mock_hass, states_dict, ed_config, extra_config=None):
    """Create a SensorReader with mock states and Energy Dashboard config."""
    def mock_get(entity_id):
        return states_dict.get(entity_id)

    def mock_async_all(domain=None):
        all_states = []
        for eid, state in states_dict.items():
            s = MagicMock()
            s.entity_id = eid
            s.state = state.state
            s.attributes = state.attributes
            if domain is None or eid.startswith(f"{domain}."):
                all_states.append(s)
        return all_states

    mock_hass.states.get = mock_get
    mock_hass.states.async_all = mock_async_all

    config = {"update_interval": 10}
    if extra_config:
        config.update(extra_config)

    reader = SensorReader(mock_hass, config)
    reader._sign_vote_warmup = 0
    reader._energy_dashboard_config = ed_config
    reader._sign_vote_warmup = 0  # unit tests exercise post-warmup voting (#487)
    return reader


# ════════════════════════════════════════════
# Growatt: split grid sensors (no combined power)
# ════════════════════════════════════════════

class TestGrowattSplitGrid:
    """Test full pipeline for Growatt with split import/export power sensors."""

    def test_exporting_2kw(self):
        """Growatt exporting 2kW: grid_power should be +2000 (SEM: positive=export)."""
        hass = MagicMock()
        ed = _make_energy_dashboard_config(
            solar_power="sensor.growatt_solar_power",
            grid_import_power=None,  # No combined sensor!
            grid_import_energy="sensor.mix_import_from_grid_today",
            grid_export_energy="sensor.mix_export_to_grid_today",
            battery_power="sensor.growatt_battery_power",
        )

        states = {
            "sensor.growatt_solar_power": _state(5000),
            "sensor.growatt_battery_power": _state(0),
            "sensor.mix_import_from_grid": _state(0, device_class="power"),
            "sensor.mix_export_to_grid": _state(2000, device_class="power"),
            "sensor.mix_import_from_grid_today": _state(10, "kWh"),
            "sensor.mix_export_to_grid_today": _state(20, "kWh"),
        }

        reader = _make_reader_with_states(hass, states, ed)
        power = reader.read_power()

        # Split sensors: grid_power = export - import = 2000 - 0 = 2000
        assert power.grid_power == 2000
        power.calculate_derived()
        assert power.grid_export_power == 2000
        assert power.grid_import_power == 0
        assert power.home_consumption_power > 0  # solar - export = 3000

    def test_importing_1500w(self):
        """Growatt importing 1.5kW: grid_power should be -1500 (SEM: negative=import)."""
        hass = MagicMock()
        ed = _make_energy_dashboard_config(
            solar_power="sensor.growatt_solar_power",
            grid_import_power=None,
            grid_import_energy="sensor.mix_import_from_grid_today",
            grid_export_energy="sensor.mix_export_to_grid_today",
            battery_power="sensor.growatt_battery_power",
        )

        states = {
            "sensor.growatt_solar_power": _state(1000),
            "sensor.growatt_battery_power": _state(0),
            "sensor.mix_import_from_grid": _state(1500, device_class="power"),
            "sensor.mix_export_to_grid": _state(0, device_class="power"),
            "sensor.mix_import_from_grid_today": _state(10, "kWh"),
            "sensor.mix_export_to_grid_today": _state(20, "kWh"),
        }

        reader = _make_reader_with_states(hass, states, ed)
        power = reader.read_power()

        assert power.grid_power == -1500
        power.calculate_derived()
        assert power.grid_import_power == 1500
        assert power.grid_export_power == 0
        assert power.home_consumption_power > 0  # solar + import = 2500

    def test_split_discovery_cached(self):
        """Split sensor discovery should only run once, then cache."""
        hass = MagicMock()
        ed = _make_energy_dashboard_config(
            solar_power="sensor.growatt_solar_power",
            grid_import_power=None,
            grid_import_energy="sensor.mix_import_from_grid_today",
            grid_export_energy="sensor.mix_export_to_grid_today",
            battery_power=None,
        )

        states = {
            "sensor.growatt_solar_power": _state(3000),
            "sensor.mix_import_from_grid": _state(500, device_class="power"),
            "sensor.mix_export_to_grid": _state(0, device_class="power"),
        }

        reader = _make_reader_with_states(hass, states, ed)

        # First read: triggers discovery
        power1 = reader.read_power()
        assert reader._split_grid_discovery["import"] is not None

        # Second read: uses cached discovery
        power2 = reader.read_power()
        assert power2.grid_power == power1.grid_power

    def test_no_split_sensors_found(self):
        """When no split sensors exist, grid_power should be 0."""
        hass = MagicMock()
        ed = _make_energy_dashboard_config(
            solar_power="sensor.growatt_solar_power",
            grid_import_power=None,
            grid_import_energy="sensor.some_energy_counter",
            grid_export_energy="sensor.some_export_counter",
            battery_power=None,
        )

        # No split power sensors in the system
        states = {
            "sensor.growatt_solar_power": _state(3000),
        }

        reader = _make_reader_with_states(hass, states, ed)
        power = reader.read_power()

        # No discovery match → grid_power stays at 0
        assert power.grid_power == 0

    def test_tlx_pac_sensors(self):
        """Growatt TLX uses pac_to_user/pac_to_grid naming."""
        hass = MagicMock()
        ed = _make_energy_dashboard_config(
            solar_power="sensor.tlx_solar_power",
            grid_import_power=None,
            grid_import_energy="sensor.tlx_import_energy",
            grid_export_energy="sensor.tlx_export_energy",
            battery_power=None,
        )

        states = {
            "sensor.tlx_solar_power": _state(8000),
            "sensor.tlx_pac_to_user_total": _state(0, device_class="power"),
            "sensor.tlx_pac_to_grid_total": _state(5000, device_class="power"),
        }

        reader = _make_reader_with_states(hass, states, ed)
        power = reader.read_power()

        assert power.grid_power == 5000  # Exporting
        power.calculate_derived()
        assert power.grid_export_power == 5000
        assert power.home_consumption_power == 3000  # 8000 - 5000


# ════════════════════════════════════════════
# DSMR/P1 smart meter: split grid sensors (NL/BE)
# ════════════════════════════════════════════

class TestDSMRSplitGrid:
    """Test full pipeline for DSMR/P1 smart meter with split power sensors.

    Common in Netherlands and Belgium — dual-tariff metering with separate
    power_consumption (import) and power_production (export) sensors.
    """

    def test_dsmr_exporting(self):
        """DSMR exporting 2kW: power_production=2000, power_consumption=0."""
        hass = MagicMock()
        ed = _make_energy_dashboard_config(
            solar_power="sensor.growatt_solar_power",
            grid_import_power=None,
            grid_import_energy="sensor.electricity_meter_energy_consumption_tariff_1",
            grid_export_energy="sensor.electricity_meter_energy_production_tariff_1",
            battery_power="sensor.sessy_power",
        )

        states = {
            "sensor.growatt_solar_power": _state(5000),
            "sensor.sessy_power": _state(0),
            "sensor.electricity_meter_power_consumption": _state(0, device_class="power"),
            "sensor.electricity_meter_power_production": _state(2000, device_class="power"),
            "sensor.electricity_meter_energy_consumption_tariff_1": _state(150, "kWh"),
            "sensor.electricity_meter_energy_production_tariff_1": _state(200, "kWh"),
        }

        reader = _make_reader_with_states(hass, states, ed)
        power = reader.read_power()

        assert power.grid_power == 2000  # export - import = 2000 - 0
        power.calculate_derived()
        assert power.grid_export_power == 2000
        assert power.grid_import_power == 0
        assert power.home_consumption_power == 3000  # 5000 - 2000

    def test_dsmr_importing(self):
        """DSMR importing 1.5kW: power_consumption=1500, power_production=0."""
        hass = MagicMock()
        ed = _make_energy_dashboard_config(
            solar_power="sensor.growatt_solar_power",
            grid_import_power=None,
            grid_import_energy="sensor.electricity_meter_energy_consumption_tariff_1",
            grid_export_energy="sensor.electricity_meter_energy_production_tariff_1",
            battery_power="sensor.sessy_power",
        )

        states = {
            "sensor.growatt_solar_power": _state(500),
            "sensor.sessy_power": _state(0),
            "sensor.electricity_meter_power_consumption": _state(1500, device_class="power"),
            "sensor.electricity_meter_power_production": _state(0, device_class="power"),
            "sensor.electricity_meter_energy_consumption_tariff_1": _state(150, "kWh"),
            "sensor.electricity_meter_energy_production_tariff_1": _state(200, "kWh"),
        }

        reader = _make_reader_with_states(hass, states, ed)
        power = reader.read_power()

        assert power.grid_power == -1500  # export - import = 0 - 1500
        power.calculate_derived()
        assert power.grid_import_power == 1500
        assert power.grid_export_power == 0
        assert power.home_consumption_power == 2000  # 500 + 1500

    def test_dsmr_dual_tariff_with_battery(self):
        """DSMR dual-tariff + two Sessy batteries: full energy balance."""
        hass = MagicMock()
        ed = _make_energy_dashboard_config(
            solar_power="sensor.growatt_solar_power",
            grid_import_power=None,
            grid_import_energy="sensor.electricity_meter_energy_consumption_tariff_1",
            grid_export_energy="sensor.electricity_meter_energy_production_tariff_1",
            battery_power="sensor.sessy_power",
        )

        states = {
            "sensor.growatt_solar_power": _state(6000),
            "sensor.sessy_power": _state(1000),  # Charging 1kW
            "sensor.electricity_meter_power_consumption": _state(0, device_class="power"),
            "sensor.electricity_meter_power_production": _state(3000, device_class="power"),
            "sensor.electricity_meter_energy_consumption_tariff_1": _state(150, "kWh"),
            "sensor.electricity_meter_energy_production_tariff_1": _state(200, "kWh"),
        }

        reader = _make_reader_with_states(hass, states, ed)
        power = reader.read_power()
        power.calculate_derived()

        # Balance: solar(6000) = home(2000) + export(3000) + charge(1000)
        assert power.grid_export_power == 3000
        assert power.battery_charge_power == 1000
        assert power.home_consumption_power == 2000
        energy_in = power.solar_power + power.grid_import_power + power.battery_discharge_power
        energy_out = power.home_consumption_power + power.grid_export_power + power.battery_charge_power + power.ev_power
        assert abs(energy_in - energy_out) < 1, f"Balance off: in={energy_in}, out={energy_out}"

    def test_dsmr_no_false_positive_heat_pump(self):
        """Heat pump power_consumption should NOT match when device filtering is active."""
        from unittest.mock import patch

        hass = MagicMock()
        ed = _make_energy_dashboard_config(
            solar_power="sensor.growatt_solar_power",
            grid_import_power=None,
            grid_import_energy="sensor.electricity_meter_energy_consumption_tariff_1",
            grid_export_energy="sensor.electricity_meter_energy_production_tariff_1",
            battery_power=None,
        )

        states = {
            "sensor.growatt_solar_power": _state(5000),
            # DSMR meter sensors (device_id = "meter_device")
            "sensor.electricity_meter_power_consumption": _state(0, device_class="power"),
            "sensor.electricity_meter_power_production": _state(3000, device_class="power"),
            # Heat pump sensor (different device_id = "heatpump_device")
            "sensor.heat_pump_power_consumption": _state(2000, device_class="power"),
            "sensor.electricity_meter_energy_consumption_tariff_1": _state(150, "kWh"),
            "sensor.electricity_meter_energy_production_tariff_1": _state(200, "kWh"),
        }

        # Mock entity registry to return device_ids
        mock_registry = MagicMock()
        def mock_async_get_entry(entity_id):
            entry = MagicMock()
            if "electricity_meter" in entity_id:
                entry.device_id = "meter_device"
            elif "heat_pump" in entity_id:
                entry.device_id = "heatpump_device"
            else:
                entry.device_id = "other_device"
            return entry
        mock_registry.async_get = mock_async_get_entry

        reader = _make_reader_with_states(hass, states, ed)

        with patch("custom_components.solar_energy_management.coordinator.sensor_reader.er.async_get", return_value=mock_registry):
            power = reader.read_power()

        # Should pick meter sensors (same device), NOT heat pump
        assert reader._split_grid_discovery["import"] == "sensor.electricity_meter_power_consumption"
        assert reader._split_grid_discovery["export"] == "sensor.electricity_meter_power_production"
        assert reader._split_grid_discovery["confidence"] == "same-device"
        assert power.grid_power == 3000  # export - import = 3000 - 0


# ════════════════════════════════════════════
# E3DC: split grid sensors
# ════════════════════════════════════════════

class TestE3DCSplitGrid:
    """Test full pipeline for E3DC with split consumption/export sensors."""

    def test_e3dc_exporting(self):
        """E3DC exporting: consumption_from_grid=0, export_to_grid=3000."""
        hass = MagicMock()
        ed = _make_energy_dashboard_config(
            solar_power="sensor.s10x_solar_production",
            grid_import_power=None,
            grid_import_energy="sensor.s10x_grid_import_energy",
            grid_export_energy="sensor.s10x_grid_export_energy",
            battery_power="sensor.s10x_battery_power",
        )

        states = {
            "sensor.s10x_solar_production": _state(6000),
            "sensor.s10x_battery_power": _state(1000),  # Charging
            "sensor.s10x_consumption_from_grid": _state(0, device_class="power"),
            "sensor.s10x_export_to_grid": _state(2000, device_class="power"),
        }

        reader = _make_reader_with_states(hass, states, ed)
        power = reader.read_power()

        assert power.grid_power == 2000
        power.calculate_derived()
        assert power.grid_export_power == 2000
        assert power.grid_import_power == 0
        assert power.home_consumption_power == 3000  # 6000 - 2000 - 1000

    def test_e3dc_importing(self):
        """E3DC importing: consumption_from_grid=1500, export_to_grid=0."""
        hass = MagicMock()
        ed = _make_energy_dashboard_config(
            solar_power="sensor.s10x_solar_production",
            grid_import_power=None,
            grid_import_energy="sensor.s10x_grid_import_energy",
            grid_export_energy="sensor.s10x_grid_export_energy",
            battery_power=None,
        )

        states = {
            "sensor.s10x_solar_production": _state(500),
            "sensor.s10x_consumption_from_grid": _state(1500, device_class="power"),
            "sensor.s10x_export_to_grid": _state(0, device_class="power"),
        }

        reader = _make_reader_with_states(hass, states, ed)
        power = reader.read_power()

        assert power.grid_power == -1500
        power.calculate_derived()
        assert power.grid_import_power == 1500
        assert power.grid_export_power == 0


# ════════════════════════════════════════════
# GivEnergy: Pattern C (grid +=export, battery +=discharge)
# ════════════════════════════════════════════

class TestGivEnergySplitGrid:
    """Test GivEnergy with split import_power/export_power sensors."""

    def test_givenergy_exporting(self):
        """GivEnergy exporting 3kW via split sensors."""
        hass = MagicMock()
        ed = _make_energy_dashboard_config(
            solar_power="sensor.givtcp_abc123_pv_power",
            grid_import_power=None,
            grid_import_energy="sensor.givtcp_abc123_grid_import_energy",
            grid_export_energy="sensor.givtcp_abc123_grid_export_energy",
            battery_power="sensor.givtcp_abc123_battery_power",
        )

        states = {
            "sensor.givtcp_abc123_pv_power": _state(6000),
            "sensor.givtcp_abc123_battery_power": _state(0),
            "sensor.givtcp_abc123_import_power": _state(0, device_class="power"),
            "sensor.givtcp_abc123_export_power": _state(3000, device_class="power"),
        }

        reader = _make_reader_with_states(hass, states, ed)
        power = reader.read_power()

        assert power.grid_power == 3000  # export - import
        power.calculate_derived()
        assert power.grid_export_power == 3000
        assert power.grid_import_power == 0
        assert power.home_consumption_power == 3000

    def test_givenergy_importing(self):
        """GivEnergy importing 2kW at night."""
        hass = MagicMock()
        ed = _make_energy_dashboard_config(
            solar_power="sensor.givtcp_abc123_pv_power",
            grid_import_power=None,
            grid_import_energy="sensor.givtcp_abc123_grid_import_energy",
            grid_export_energy="sensor.givtcp_abc123_grid_export_energy",
            battery_power="sensor.givtcp_abc123_battery_power",
        )

        states = {
            "sensor.givtcp_abc123_pv_power": _state(0),
            "sensor.givtcp_abc123_battery_power": _state(0),
            "sensor.givtcp_abc123_import_power": _state(2000, device_class="power"),
            "sensor.givtcp_abc123_export_power": _state(0, device_class="power"),
        }

        reader = _make_reader_with_states(hass, states, ed)
        power = reader.read_power()

        assert power.grid_power == -2000
        power.calculate_derived()
        assert power.grid_import_power == 2000
        assert power.grid_export_power == 0


# ════════════════════════════════════════════
# Fox ESS: Pattern A (grid +=export, battery +=charge) — combined
# ════════════════════════════════════════════

class TestFoxESSCombined:
    """Test Fox ESS with combined grid_ct sensor (Pattern A)."""

    def test_foxess_exporting(self):
        """Fox ESS exporting: grid_ct positive = export."""
        hass = MagicMock()
        ed = _make_energy_dashboard_config(
            solar_power="sensor.foxess_pv1_power",
            grid_import_power="sensor.foxess_grid_ct",
            battery_power="sensor.foxess_battery_power",
        )

        states = {
            "sensor.foxess_pv1_power": _state(5000),
            "sensor.foxess_grid_ct": _state(2000),     # +2kW = export
            "sensor.foxess_battery_power": _state(1000),  # +1kW = charge
        }

        reader = _make_reader_with_states(hass, states, ed)
        power = reader.read_power()
        power.calculate_derived()

        # Pattern A: same as SEM convention
        assert power.grid_export_power == 2000
        assert power.grid_import_power == 0
        assert power.battery_charge_power == 1000
        assert power.home_consumption_power == 2000  # 5000 - 2000 - 1000


# ════════════════════════════════════════════
# Alpha ESS: Pattern C (grid +=export, battery +=discharge) — combined
# ════════════════════════════════════════════

class TestAlphaESSCombined:
    """Test Alpha ESS Modbus with combined pmeter (Pattern C)."""

    def test_alphaess_exporting_discharging(self):
        """Alpha ESS exporting 1kW, battery discharging 500W."""
        hass = MagicMock()
        ed = _make_energy_dashboard_config(
            solar_power="sensor.alpha_ess_ppv1",
            grid_import_power="sensor.alpha_ess_pmeter_l1",
            battery_power="sensor.alpha_ess_pbat",
        )

        states = {
            "sensor.alpha_ess_ppv1": _state(3000),
            "sensor.alpha_ess_pmeter_l1": _state(1000),   # +1kW = export
            "sensor.alpha_ess_pbat": _state(500),          # +500W = discharge
        }

        reader = _make_reader_with_states(hass, states, ed)
        # Pattern C: grid +=export (same as SEM), battery +=discharge (opposite of SEM)
        # #404: state is per-battery-id keyed. Fleet/single-battery
        # path uses the ``_FLEET_BID`` sentinel.
        reader._battery_sign_inverted = {reader._FLEET_BID: True}
        reader._battery_sign_detected = {reader._FLEET_BID: True}
        power = reader.read_power()
        power.calculate_derived()

        assert power.grid_export_power == 1000
        assert power.battery_discharge_power == 500
        assert power.home_consumption_power == 2500  # 3000 + 500 - 1000


# ════════════════════════════════════════════
# Senec: Pattern B (grid +=import, battery +=discharge) — split
# ════════════════════════════════════════════

class TestSenecSplitGrid:
    """Test Senec with split grid_imported/exported_power sensors."""

    def test_senec_exporting(self):
        """Senec exporting via split sensors."""
        hass = MagicMock()
        ed = _make_energy_dashboard_config(
            solar_power="sensor.senec_solar_generated_power",
            grid_import_power=None,
            grid_import_energy="sensor.senec_grid_imported_energy",
            grid_export_energy="sensor.senec_grid_exported_energy",
            battery_power="sensor.senec_battery_state_power",
        )

        states = {
            "sensor.senec_solar_generated_power": _state(5000),
            "sensor.senec_battery_state_power": _state(0),
            "sensor.senec_grid_imported_power": _state(0, device_class="power"),
            "sensor.senec_grid_exported_power": _state(3000, device_class="power"),
        }

        reader = _make_reader_with_states(hass, states, ed)
        power = reader.read_power()

        assert power.grid_power == 3000
        power.calculate_derived()
        assert power.grid_export_power == 3000
        assert power.home_consumption_power == 2000

    def test_senec_importing(self):
        """Senec importing via split sensors."""
        hass = MagicMock()
        ed = _make_energy_dashboard_config(
            solar_power="sensor.senec_solar_generated_power",
            grid_import_power=None,
            grid_import_energy="sensor.senec_grid_imported_energy",
            grid_export_energy="sensor.senec_grid_exported_energy",
            battery_power=None,
        )

        states = {
            "sensor.senec_solar_generated_power": _state(500),
            "sensor.senec_grid_imported_power": _state(1500, device_class="power"),
            "sensor.senec_grid_exported_power": _state(0, device_class="power"),
        }

        reader = _make_reader_with_states(hass, states, ed)
        power = reader.read_power()

        assert power.grid_power == -1500
        power.calculate_derived()
        assert power.grid_import_power == 1500


# ════════════════════════════════════════════
# RCT Power: Pattern B (grid +=import, battery +=discharge) — combined
# ════════════════════════════════════════════

class TestRCTPowerCombined:
    """Test RCT Power with combined grid sensor (Pattern B)."""

    def test_rctpower_importing(self):
        """RCT Power importing: grid positive = import."""
        hass = MagicMock()
        ed = _make_energy_dashboard_config(
            solar_power="sensor.rct_generators_power",
            grid_import_power="sensor.rct_grid_power",
            battery_power="sensor.rct_battery_power",
        )

        states = {
            "sensor.rct_generators_power": _state(2000),
            "sensor.rct_grid_power": _state(1500),     # +1500 = import (Pattern B)
            "sensor.rct_battery_power": _state(500),   # +500 = discharge (Pattern B)
        }

        reader = _make_reader_with_states(hass, states, ed)
        # Pattern B: grid +=import, battery +=discharge — both opposite of SEM
        reader._grid_sign_inverted = True
        # #404: state is per-battery-id keyed. Fleet path uses ``_FLEET_BID``.
        reader._battery_sign_inverted = {reader._FLEET_BID: True}
        reader._grid_sign_detected = True
        reader._battery_sign_detected = {reader._FLEET_BID: True}
        power = reader.read_power()
        power.calculate_derived()

        assert power.grid_import_power == 1500
        assert power.battery_discharge_power == 500
        assert power.home_consumption_power > 0


# ════════════════════════════════════════════
# KSTAR: Pattern A (grid +=export, battery +=charge) — combined
# ════════════════════════════════════════════

class TestKSTARCombined:
    """Test KSTAR via ha-solarman with combined grid sensor (Pattern A)."""

    def test_kstar_exporting_charging(self):
        """KSTAR exporting 2kW, battery charging 1kW."""
        hass = MagicMock()
        ed = _make_energy_dashboard_config(
            solar_power="sensor.kstar_total_pv_power",
            grid_import_power="sensor.kstar_total_grid_power",
            battery_power="sensor.kstar_battery_power",
        )

        states = {
            "sensor.kstar_total_pv_power": _state(6000),
            "sensor.kstar_total_grid_power": _state(2000),  # +2kW = export
            "sensor.kstar_battery_power": _state(1000),     # +1kW = charge
        }

        reader = _make_reader_with_states(hass, states, ed)
        power = reader.read_power()
        power.calculate_derived()

        # Pattern A: same as SEM convention
        assert power.grid_export_power == 2000
        assert power.battery_charge_power == 1000
        assert power.home_consumption_power == 3000  # 6000 - 2000 - 1000

    @pytest.mark.asyncio
    async def test_kstar_grid_charge_and_percent_limit_control(self):
        """(#1158) The control side, end to end: the hybrid profile's own
        entities → roles → the option each one fills → the generic adapter →
        the switch, the charge level and a discharge limit in percent."""
        from custom_components.solar_energy_management.coordinator.actuate_battery import (
            actuate_battery,
        )
        from custom_components.solar_energy_management.coordinator.battery_adapters import (
            adapter_for,
        )
        from custom_components.solar_energy_management.coordinator.charger_types import (
            BatteryDecision,
            BatteryIntent,
        )
        from custom_components.solar_energy_management.tests import (
            test_1158_switch_grid_charge as kstar,
        )

        hass = kstar._Hass()
        adapter = adapter_for(hass, kstar._accepted_config(hass))
        assert adapter.supports_forced_charge

        await actuate_battery(BatteryDecision(
            battery_id="b1", intent=BatteryIntent.FORCE_CHARGE, target_soc=90.0,
            charge_power_w=3000.0, duration_min=120), adapter)
        assert hass.read(kstar.SWITCH) == "on"
        assert float(hass.read(kstar.TARGET)) == 90.0

        await actuate_battery(BatteryDecision(
            battery_id="b1", intent=BatteryIntent.STOP_FORCE_CHARGE), adapter)
        assert hass.read(kstar.SWITCH) == "off"

        # the car charges at night: keep the pack out of it (100 % = 10 kW)
        await actuate_battery(BatteryDecision(
            battery_id="b1", intent=BatteryIntent.LIMIT_DISCHARGE,
            discharge_limit_w=0.0), adapter)
        assert float(hass.read(kstar.LIMIT)) == 1.0     # the register's least
        await actuate_battery(BatteryDecision(
            battery_id="b1", intent=BatteryIntent.NORMAL), adapter)
        assert float(hass.read(kstar.LIMIT)) == 100.0


# ════════════════════════════════════════════
# Sessy: Battery-only with external P1 meter
# ════════════════════════════════════════════

class TestSessyBatteryOnly:
    """Test Sessy battery system (no PV, grid via DSMR P1 meter)."""

    def test_sessy_charging_from_grid(self):
        """Sessy charging from grid: battery negative = charge, grid importing."""
        hass = MagicMock()
        ed = _make_energy_dashboard_config(
            solar_power=None,
            grid_import_power=None,
            grid_import_energy="sensor.electricity_meter_energy_consumption",
            grid_export_energy="sensor.electricity_meter_energy_production",
            battery_power="sensor.sessy_battery_power",
        )

        states = {
            "sensor.sessy_battery_power": _state(2000),  # Charging
            "sensor.electricity_meter_power_consumption": _state(3000, device_class="power"),
            "sensor.electricity_meter_power_production": _state(0, device_class="power"),
        }

        reader = _make_reader_with_states(hass, states, ed)
        power = reader.read_power()
        power.calculate_derived()

        assert power.grid_import_power == 3000
        assert power.battery_charge_power == 2000
        assert power.home_consumption_power == 1000  # 3000 - 2000

    def test_sessy_discharging_to_home(self):
        """Sessy discharging to home, reducing grid import."""
        hass = MagicMock()
        ed = _make_energy_dashboard_config(
            solar_power=None,
            grid_import_power=None,
            grid_import_energy="sensor.electricity_meter_energy_consumption",
            grid_export_energy="sensor.electricity_meter_energy_production",
            battery_power="sensor.sessy_battery_power",
        )

        states = {
            "sensor.sessy_battery_power": _state(-1500),  # Discharging
            "sensor.electricity_meter_power_consumption": _state(500, device_class="power"),
            "sensor.electricity_meter_power_production": _state(0, device_class="power"),
        }

        reader = _make_reader_with_states(hass, states, ed)
        power = reader.read_power()
        power.calculate_derived()

        assert power.grid_import_power == 500
        assert power.battery_discharge_power == 1500
        assert power.home_consumption_power == 2000  # 500 + 1500


class TestMarstekVenusBatteryOnly:
    """(#1549) A Marstek Venus on its Modbus integration: a battery with no
    solar of its own, the grid on a P1 meter. Its power sensor reads
    positive while it charges."""

    def _power(self, battery_w, import_w, export_w=0):
        ed = _make_energy_dashboard_config(
            solar_power=None,
            grid_import_power=None,
            grid_import_energy="sensor.electricity_meter_energy_consumption",
            grid_export_energy="sensor.electricity_meter_energy_production",
            battery_power="sensor.marstek_venus_e_battery_power",
        )
        states = {
            "sensor.marstek_venus_e_battery_power": _state(battery_w),
            "sensor.electricity_meter_power_consumption": _state(import_w, device_class="power"),
            "sensor.electricity_meter_power_production": _state(export_w, device_class="power"),
        }
        power = _make_reader_with_states(MagicMock(), states, ed).read_power()
        power.calculate_derived()
        return power

    def test_charging_from_the_grid(self):
        power = self._power(2500, 3200)
        assert power.grid_import_power == 3200
        assert power.battery_charge_power == 2500
        assert power.home_consumption_power == 700

    def test_feeding_the_house(self):
        power = self._power(-780, 120)
        assert power.battery_discharge_power == 780
        assert power.home_consumption_power == 900

    def test_idle(self):
        power = self._power(0, 640)
        assert power.battery_charge_power == 0 and power.battery_discharge_power == 0
        assert power.home_consumption_power == 640


# ════════════════════════════════════════════
# FENECON Home: read through the HA Energy Dashboard (#802)
# ════════════════════════════════════════════


class TestFENECONEnergyDashboard:
    """FENECON Home 11 through the Energy Dashboard mapping (#802).

    No battery sign convention is asserted here, on purpose: that install
    feeds SEM through separate import/export statistics (sign-free), and no
    FENECON battery-power export has ever been seen from a real system.
    Inventing one would be the #530 mistake in test form.

    What #802 actually was: with a 10.3 kW Wattpilot session running, SEM's
    *Haus* tile read ~672 W while the Energy Dashboard's total consumption
    read ~10.94 kW — both correct, because SEM's home consumption EXCLUDES
    the EV. The numbers below are the reporter's own.
    """

    def _reader(self, hass, ev_w):
        ed = _make_energy_dashboard_config(
            solar_power="sensor.fenecon_home_production_active_power",
            grid_import_power=None,
            grid_import_energy="sensor.fenecon_home_grid_energy_consumption",
            grid_export_energy="sensor.fenecon_home_grid_energy_production",
            battery_power="sensor.fenecon_home_ess_active_power",
        )
        states = {
            "sensor.fenecon_home_production_active_power": _state(4000),
            "sensor.fenecon_home_grid_power_consumption": _state(
                6972, device_class="power"),
            "sensor.fenecon_home_grid_power_production": _state(
                0, device_class="power"),
            "sensor.fenecon_home_ess_active_power": _state(0),
            "sensor.wattpilot_power": _state(ev_w, device_class="power"),
        }
        return _make_reader_with_states(
            hass, states, ed,
            extra_config={"ev_power_sensor": "sensor.wattpilot_power"})

    def test_home_excludes_the_ev_session(self):
        power = self._reader(MagicMock(), 10300).read_power()
        power.calculate_derived()

        assert power.grid_import_power == 6972
        assert power.ev_power == pytest.approx(10300, abs=1)
        # 4000 solar + 6972 import − 10300 EV = 672 W of actual house
        assert power.home_consumption_power == pytest.approx(672, abs=1)

    def test_home_plus_ev_equals_the_energy_dashboard_total(self):
        power = self._reader(MagicMock(), 10300).read_power()
        power.calculate_derived()

        # The reporter's Energy Dashboard read ~10.94 kW for the same moment.
        assert power.home_consumption_power + power.ev_power == \
            pytest.approx(10972, abs=1)

    def test_without_a_session_the_house_carries_it_all(self):
        power = self._reader(MagicMock(), 0).read_power()
        power.calculate_derived()

        assert power.ev_power == 0
        assert power.home_consumption_power == pytest.approx(10972, abs=1)


# ════════════════════════════════════════════
# Manual grid power entity override
# ════════════════════════════════════════════

class TestManualGridConfig:
    """Test manual grid import/export power entity configuration.

    When auto-detection fails, users can manually set grid power sensors
    in Tariff & Advanced settings. These override all auto-detection.
    """

    def test_manual_override_exporting(self):
        """Manual grid sensors: exporting 2kW."""
        hass = MagicMock()
        ed = _make_energy_dashboard_config(
            solar_power="sensor.solar_power",
            grid_import_power=None,
            grid_import_energy="sensor.grid_energy_import",
            grid_export_energy="sensor.grid_energy_export",
            battery_power=None,
        )

        states = {
            "sensor.solar_power": _state(5000),
            "sensor.my_grid_import_w": _state(0, device_class="power"),
            "sensor.my_grid_export_w": _state(2000, device_class="power"),
        }

        reader = _make_reader_with_states(hass, states, ed, extra_config={
            "grid_import_power_entity": "sensor.my_grid_import_w",
            "grid_export_power_entity": "sensor.my_grid_export_w",
        })
        power = reader.read_power()

        assert power.grid_power == 2000
        power.calculate_derived()
        assert power.grid_export_power == 2000
        assert power.grid_import_power == 0

    def test_manual_override_importing(self):
        """Manual grid sensors: importing 1.5kW."""
        hass = MagicMock()
        ed = _make_energy_dashboard_config(
            solar_power="sensor.solar_power",
            grid_import_power=None,
            grid_import_energy="sensor.grid_energy_import",
            grid_export_energy="sensor.grid_energy_export",
            battery_power=None,
        )

        states = {
            "sensor.solar_power": _state(500),
            "sensor.my_grid_import_w": _state(1500, device_class="power"),
            "sensor.my_grid_export_w": _state(0, device_class="power"),
        }

        reader = _make_reader_with_states(hass, states, ed, extra_config={
            "grid_import_power_entity": "sensor.my_grid_import_w",
            "grid_export_power_entity": "sensor.my_grid_export_w",
        })
        power = reader.read_power()

        assert power.grid_power == -1500
        power.calculate_derived()
        assert power.grid_import_power == 1500
        assert power.grid_export_power == 0

    def test_manual_overrides_auto_detection(self):
        """Manual config takes priority over Energy Dashboard stat_rate."""
        hass = MagicMock()
        ed = _make_energy_dashboard_config(
            solar_power="sensor.solar_power",
            grid_import_power="sensor.wrong_combined_sensor",  # Would be used by auto
            grid_import_energy="sensor.grid_energy_import",
            grid_export_energy="sensor.grid_energy_export",
            battery_power=None,
        )

        states = {
            "sensor.solar_power": _state(3000),
            "sensor.wrong_combined_sensor": _state(9999, device_class="power"),
            "sensor.correct_import": _state(500, device_class="power"),
            "sensor.correct_export": _state(0, device_class="power"),
        }

        reader = _make_reader_with_states(hass, states, ed, extra_config={
            "grid_import_power_entity": "sensor.correct_import",
            "grid_export_power_entity": "sensor.correct_export",
        })
        power = reader.read_power()

        # Manual config wins — should NOT use wrong_combined_sensor (9999)
        assert power.grid_power == -500  # 0 - 500
        power.calculate_derived()
        assert power.grid_import_power == 500

    def test_manual_import_only(self):
        """Only import entity set, export defaults to 0."""
        hass = MagicMock()
        ed = _make_energy_dashboard_config(
            solar_power="sensor.solar_power",
            grid_import_power=None,
            grid_import_energy="sensor.grid_energy_import",
            grid_export_energy="sensor.grid_energy_export",
            battery_power=None,
        )

        states = {
            "sensor.solar_power": _state(1000),
            "sensor.my_grid_import_w": _state(800, device_class="power"),
        }

        reader = _make_reader_with_states(hass, states, ed, extra_config={
            "grid_import_power_entity": "sensor.my_grid_import_w",
        })
        power = reader.read_power()

        assert power.grid_power == -800  # 0 - 800
        power.calculate_derived()
        assert power.grid_import_power == 800
        assert power.grid_export_power == 0

    def test_no_manual_config_falls_through(self):
        """Without manual config, normal auto-detection runs."""
        hass = MagicMock()
        ed = _make_energy_dashboard_config(
            solar_power="sensor.solar_power",
            grid_import_power="sensor.grid_combined",
            battery_power=None,
        )

        states = {
            "sensor.solar_power": _state(3000),
            "sensor.grid_combined": _state(1500, device_class="power"),
        }

        # No manual override in config
        reader = _make_reader_with_states(hass, states, ed)
        power = reader.read_power()

        # Should use Energy Dashboard combined sensor
        assert power.grid_power == 1500

    def test_manual_energy_balance(self):
        """Full energy balance with manual grid sensors + battery."""
        hass = MagicMock()
        ed = _make_energy_dashboard_config(
            solar_power="sensor.solar_power",
            grid_import_power=None,
            grid_import_energy="sensor.grid_energy_import",
            grid_export_energy="sensor.grid_energy_export",
            battery_power="sensor.battery_power",
        )

        states = {
            "sensor.solar_power": _state(6000),
            "sensor.battery_power": _state(1000),  # Charging
            "sensor.manual_import": _state(0, device_class="power"),
            "sensor.manual_export": _state(3000, device_class="power"),
        }

        reader = _make_reader_with_states(hass, states, ed, extra_config={
            "grid_import_power_entity": "sensor.manual_import",
            "grid_export_power_entity": "sensor.manual_export",
        })
        power = reader.read_power()
        power.calculate_derived()

        # Balance: solar(6000) = home(2000) + export(3000) + charge(1000)
        energy_in = power.solar_power + power.grid_import_power + power.battery_discharge_power
        energy_out = power.home_consumption_power + power.grid_export_power + power.battery_charge_power + power.ev_power
        assert abs(energy_in - energy_out) < 1, f"Balance off: in={energy_in}, out={energy_out}"


# ════════════════════════════════════════════
# #551 — battery power_config Two-sensor + stat_soc (Fronius Verto)
# ════════════════════════════════════════════

class TestBatteryPowerConfigPipeline:
    """#551 full pipeline: HA battery dialog 'Two sensors' + explicit SOC.

    The reporter's Fronius Verto 15.0 Plus: power_config carries separate
    discharge (stat_rate_from) / charge (stat_rate_to) sensors and stat_soc;
    there is NO combined battery power entity and no top-level stat_rate.
    Pre-fix SEM saw no battery power ('sensor unavailable') and SOC 0%.
    """

    def test_fronius_verto_two_sensor_battery_with_soc(self):
        hass = MagicMock()
        ed = _make_energy_dashboard_config(
            solar_power="sensor.fronius_pv_power",
            grid_import_power="sensor.fronius_meter_power",
            battery_power=None,  # two-sensor mode: no combined entity
        )
        ed.battery_power_from = "sensor.fronius_storage_discharging_power"
        ed.battery_power_to = "sensor.fronius_storage_charging_power"
        ed.battery_soc = "sensor.fronius_ladezustand"
        ed.battery_soc_list = ["sensor.fronius_ladezustand"]
        ed.has_battery = True
        states = {
            "sensor.fronius_pv_power": _state(6000),
            "sensor.fronius_meter_power": _state(0),
            "sensor.fronius_storage_charging_power": _state(2500),
            "sensor.fronius_storage_discharging_power": _state(0),
            "sensor.fronius_ladezustand": _state(63, unit="%"),
        }
        reader = _make_reader_with_states(hass, states, ed)
        power = _settled_read(reader)
        power.calculate_derived()

        # net = charge − discharge → +2500 (SEM convention: + = charging)
        assert power.battery_power == 2500
        assert power.battery_charge_power == 2500
        assert power.battery_discharge_power == 0
        # SOC comes from stat_soc, deterministically — no heuristics
        assert power.battery_soc == 63
        assert power.battery_soc_unavailable is False

    def test_fronius_verto_two_sensor_discharging(self):
        hass = MagicMock()
        ed = _make_energy_dashboard_config(
            solar_power="sensor.fronius_pv_power",
            grid_import_power="sensor.fronius_meter_power",
            battery_power=None,
        )
        ed.battery_power_from = "sensor.fronius_storage_discharging_power"
        ed.battery_power_to = "sensor.fronius_storage_charging_power"
        ed.battery_soc = "sensor.fronius_ladezustand"
        ed.battery_soc_list = ["sensor.fronius_ladezustand"]
        ed.has_battery = True
        states = {
            "sensor.fronius_pv_power": _state(0),
            "sensor.fronius_meter_power": _state(0),
            "sensor.fronius_storage_charging_power": _state(0),
            "sensor.fronius_storage_discharging_power": _state(1800),
            "sensor.fronius_ladezustand": _state(40, unit="%"),
        }
        reader = _make_reader_with_states(hass, states, ed)
        power = _settled_read(reader)
        power.calculate_derived()

        assert power.battery_power == -1800  # − = discharging (SEM)
        assert power.battery_discharge_power == 1800
        assert power.battery_soc == 40

    def test_inverted_battery_power_config(self):
        """power_config.stat_rate_inverted: HA's battery sign is + while
        discharging, so an Inverted sensor reads + while charging — SEM's
        sign. Read as it is (#1194; #551 flipped it the wrong way)."""
        hass = MagicMock()
        ed = _make_energy_dashboard_config(
            solar_power="sensor.pv",
            grid_import_power="sensor.grid",
            battery_power="sensor.batt_inverted",
        )
        ed.battery_power_inverted = True
        states = {
            "sensor.pv": _state(4000),
            "sensor.grid": _state(0),
            "sensor.batt_inverted": _state(1200),  # raw: +1200 = charge
        }
        reader = _make_reader_with_states(hass, states, ed)
        power = reader.read_power()
        power.calculate_derived()

        assert power.battery_power == 1200  # as it is → charge

    def test_battery_power_sensor_override_on_ed_path(self):
        """#597 — the SEM ``battery_power_sensor`` override must be honoured on
        the Energy-Dashboard path (it was only wired on the legacy path, while
        ``battery_soc_sensor`` was wired on both). Repro: a Huawei install whose
        Energy Dashboard exposes battery charge/discharge ENERGY only
        (``batt:pwr=none``); the user set ``battery_power_sensor`` to a real
        combined power sensor → SEM read null. Now it reads the override."""
        hass = MagicMock()
        ed = _make_energy_dashboard_config(
            solar_power="sensor.pv",
            grid_import_power="sensor.grid",
            battery_power=None,          # batt:pwr=none — ED exposes energy only
        )
        states = {
            "sensor.pv": _state(4000),
            "sensor.grid": _state(0),
            "sensor.batt_override": _state(-1800),  # −1800 W = discharging (SEM)
        }
        reader = _make_reader_with_states(
            hass, states, ed,
            extra_config={"battery_power_sensor": "sensor.batt_override"},
        )
        power = reader.read_power()
        power.calculate_derived()

        assert power.battery_power == -1800  # override honoured, not null/0

    def test_solar_power_sensor_override_on_ed_path(self):
        """#592 — the SEM solar power override (config key
        ``solar_production_sensor`` → ``solar_power_sensor``) must be honoured on
        the Energy-Dashboard path (sibling of the #597 battery override). Repro:
        a SolarEdge+Sonnen install exposes solar ENERGY only, so ``ed.solar_power``
        is None → the Home balance read solar=0 → Home clamped to 0. The override
        supplies a real solar power sensor."""
        hass = MagicMock()
        ed = _make_energy_dashboard_config(
            solar_power=None,               # ED exposes solar energy only
            grid_import_power="sensor.grid",
            battery_power=None,
        )
        states = {
            "sensor.grid": _state(0),
            "sensor.solar_override": _state(4200),
        }
        reader = _make_reader_with_states(
            hass, states, ed,
            extra_config={"solar_production_sensor": "sensor.solar_override"},
        )
        power = reader.read_power()
        power.calculate_derived()

        assert power.solar_power == 4200  # override honoured, not 0

    def test_no_battery_power_override_still_null_when_ed_has_none(self):
        """Guard the other side: with NO override and ``batt:pwr=none`` the
        reader still reports 0 (unchanged behaviour — the fix only adds the
        override branch, it doesn't fabricate a value)."""
        hass = MagicMock()
        ed = _make_energy_dashboard_config(
            solar_power="sensor.pv",
            grid_import_power="sensor.grid",
            battery_power=None,
        )
        states = {"sensor.pv": _state(4000), "sensor.grid": _state(0)}
        reader = _make_reader_with_states(hass, states, ed)
        power = reader.read_power()
        power.calculate_derived()

        assert power.battery_power == 0

    def test_two_sensor_grid_power_config_pipeline(self):
        """#553 review B1 — declared two-sensor GRID pair must be consumed
        as export − import (manual-override semantics), not read as a
        combined sensor. Pre-fix the import side landed in
        grid_import_power and was read as combined (always-positive =
        phantom export)."""
        hass = MagicMock()
        ed = _make_energy_dashboard_config(
            solar_power="sensor.pv",
            grid_import_power=None,
            battery_power="sensor.batt",
        )
        ed.grid_power_from = "sensor.grid_import_p"
        ed.grid_power_to = "sensor.grid_export_p"
        states = {
            "sensor.pv": _state(1000),
            "sensor.batt": _state(0),
            "sensor.grid_import_p": _state(1500),  # importing 1.5 kW
            "sensor.grid_export_p": _state(0),
        }
        reader = _make_reader_with_states(hass, states, ed)
        power = reader.read_power()
        power.calculate_derived()

        assert power.grid_power == -1500  # SEM convention: − = import
        assert power.grid_import_power == 1500
        assert power.grid_export_power == 0

    def test_two_two_sensor_batteries_summed(self):
        """#553 — a fleet of TWO two-sensor batteries: per-battery nets
        computed and summed; pairs are never sign-flipped."""
        hass = MagicMock()
        ed = _make_energy_dashboard_config(
            solar_power="sensor.pv",
            grid_import_power="sensor.grid",
            battery_power=None,
        )
        ed.battery_power_pairs = [
            ("sensor.b1_discharge_p", "sensor.b1_charge_p"),
            ("sensor.b2_discharge_p", "sensor.b2_charge_p"),
        ]
        ed.battery_power_from = "sensor.b1_discharge_p"
        ed.battery_power_to = "sensor.b1_charge_p"
        ed.has_battery = True
        states = {
            "sensor.pv": _state(5000),
            "sensor.grid": _state(0),
            "sensor.b1_charge_p": _state(2000),
            "sensor.b1_discharge_p": _state(0),
            "sensor.b2_charge_p": _state(0),
            "sensor.b2_discharge_p": _state(500),
        }
        reader = _make_reader_with_states(hass, states, ed)
        power = reader.read_power()
        power.calculate_derived()

        # b1 charging 2000, b2 discharging 500 → fleet net +1500
        assert power.battery_power == 1500
        assert power.batteries["b1"].power_w == 2000
        assert power.batteries["b2"].power_w == -500

    def test_soc_precedence_sem_option_beats_stat_soc(self):
        """SEM's explicit battery_soc_sensor option outranks the Energy
        Dashboard's stat_soc (#550 manual override stays authoritative)."""
        hass = MagicMock()
        ed = _make_energy_dashboard_config(
            solar_power="sensor.pv",
            grid_import_power="sensor.grid",
            battery_power="sensor.batt",
        )
        ed.battery_soc = "sensor.ed_soc"
        states = {
            "sensor.pv": _state(1000),
            "sensor.grid": _state(0),
            "sensor.batt": _state(0),
            "sensor.ed_soc": _state(50, unit="%"),
            "sensor.user_soc": _state(77, unit="%"),
        }
        reader = _make_reader_with_states(
            hass, states, ed,
            extra_config={"battery_soc_sensor": "sensor.user_soc"},
        )
        power = _settled_read(reader)
        assert power.battery_soc == 77


# ════════════════════════════════════════════
# Combined grid sensor (Huawei, SolarEdge, etc.)
# ════════════════════════════════════════════

class TestCombinedGridSensor:
    """Verify combined grid sensor pipeline for all sign convention patterns."""

    def test_pattern_a_export_charge(self):
        """Pattern A (Huawei, SMA, Victron): grid +=export, battery +=charge."""
        hass = MagicMock()
        ed = _make_energy_dashboard_config(
            solar_power="sensor.inverter_power",
            grid_import_power="sensor.grid_power",
            battery_power="sensor.battery_power",
        )
        states = {
            "sensor.inverter_power": _state(6000),
            "sensor.grid_power": _state(3000),    # +3kW export
            "sensor.battery_power": _state(1000),  # +1kW charge
        }
        reader = _make_reader_with_states(hass, states, ed)
        power = reader.read_power()
        power.calculate_derived()

        assert power.grid_export_power == 3000
        assert power.grid_import_power == 0
        assert power.battery_charge_power == 1000
        assert power.battery_discharge_power == 0
        assert power.home_consumption_power == 2000  # 6000 - 3000 - 1000

    def test_pattern_b_import_discharge(self):
        """Pattern B (Fronius, Enphase, Powerwall, Kostal, SolarEdge): grid +=import, battery +=discharge.

        SEM auto-detects and negates both. Raw values are opposite of SEM convention.
        After sign correction: grid_power becomes negative (import), battery_power becomes negative (discharge).
        """
        hass = MagicMock()
        ed = _make_energy_dashboard_config(
            solar_power="sensor.solar_power",
            grid_import_power="sensor.grid_power",
            battery_power="sensor.battery_power",
        )
        # Raw: +1500 means importing, +500 means discharging
        states = {
            "sensor.solar_power": _state(3000),
            "sensor.grid_power": _state(1500),    # +1500 = importing (opposite)
            "sensor.battery_power": _state(500),   # +500 = discharging (opposite)
        }
        reader = _make_reader_with_states(hass, states, ed)
        # Simulate sign correction (normally done by auto-detect over multiple cycles)
        reader._grid_sign_inverted = True
        # #404: state is per-battery-id keyed. Fleet path uses ``_FLEET_BID``.
        reader._battery_sign_inverted = {reader._FLEET_BID: True}
        reader._grid_sign_detected = True
        reader._battery_sign_detected = {reader._FLEET_BID: True}
        power = reader.read_power()
        power.calculate_derived()

        # After negation: grid=-1500 (import), battery=-500 (discharge)
        assert power.grid_import_power == 1500
        assert power.grid_export_power == 0
        assert power.battery_discharge_power == 500
        assert power.battery_charge_power == 0
        assert power.home_consumption_power > 0

    def test_pattern_c_export_discharge(self):
        """Pattern C (GoodWe, Sonnen): grid +=export, battery +=discharge."""
        hass = MagicMock()
        ed = _make_energy_dashboard_config(
            solar_power="sensor.solar_power",
            grid_import_power="sensor.grid_power",
            battery_power="sensor.battery_power",
        )
        states = {
            "sensor.solar_power": _state(4000),
            "sensor.grid_power": _state(1000),     # +1kW export (SEM match)
            "sensor.battery_power": _state(800),    # +800W discharge (opposite)
        }
        reader = _make_reader_with_states(hass, states, ed)
        # #404: state is per-battery-id keyed. Fleet/single-battery
        # path uses the ``_FLEET_BID`` sentinel.
        reader._battery_sign_inverted = {reader._FLEET_BID: True}
        reader._battery_sign_detected = {reader._FLEET_BID: True}
        power = reader.read_power()
        power.calculate_derived()

        assert power.grid_export_power == 1000
        assert power.battery_discharge_power == 800
        assert power.home_consumption_power > 0

    def test_pattern_d_import_charge(self):
        """Pattern D (SolaX): grid +=import, battery +=charge."""
        hass = MagicMock()
        ed = _make_energy_dashboard_config(
            solar_power="sensor.solar_power",
            grid_import_power="sensor.grid_power",
            battery_power="sensor.battery_power",
        )
        states = {
            "sensor.solar_power": _state(2000),
            "sensor.grid_power": _state(500),      # +500W import (opposite)
            "sensor.battery_power": _state(300),    # +300W charge (SEM match)
        }
        reader = _make_reader_with_states(hass, states, ed)
        reader._grid_sign_inverted = True
        reader._grid_sign_detected = True
        power = reader.read_power()
        power.calculate_derived()

        assert power.grid_import_power == 500
        assert power.battery_charge_power == 300
        assert power.home_consumption_power > 0


# ════════════════════════════════════════════
# Solar-only config (no grid)
# ════════════════════════════════════════════

class TestSolarOnly:
    """Test with solar configured but no grid sensor."""

    def test_solar_only_no_grid(self):
        """Solar only: grid_power should be 0, home = solar."""
        hass = MagicMock()
        ed = _make_energy_dashboard_config(
            solar_power="sensor.solar_power",
            grid_import_power=None,
            grid_import_energy=None,
            grid_export_energy=None,
            battery_power=None,
        )

        states = {
            "sensor.solar_power": _state(4000),
        }

        reader = _make_reader_with_states(hass, states, ed)
        power = reader.read_power()

        assert power.solar_power == 4000
        assert power.grid_power == 0
        power.calculate_derived()
        assert power.home_consumption_power == 4000  # All solar → home


# ════════════════════════════════════════════
# Energy balance validation
# ════════════════════════════════════════════

class TestEnergyBalance:
    """Verify energy balance holds for all grid modes."""

    def test_balance_split_grid(self):
        """Split grid: solar + import = home + export + charge."""
        hass = MagicMock()
        ed = _make_energy_dashboard_config(
            solar_power="sensor.solar",
            grid_import_power=None,
            grid_import_energy="sensor.import_total",
            grid_export_energy="sensor.export_total",
            battery_power="sensor.battery",
        )

        states = {
            "sensor.solar": _state(5000),
            "sensor.battery": _state(1000),  # Charging 1kW
            "sensor.mix_import_from_grid": _state(500, device_class="power"),
            "sensor.mix_export_to_grid": _state(0, device_class="power"),
        }

        reader = _make_reader_with_states(hass, states, ed)
        power = reader.read_power()
        power.calculate_derived()

        # Balance: solar + import + discharge = home + export + charge + EV
        energy_in = power.solar_power + power.grid_import_power + power.battery_discharge_power
        energy_out = power.home_consumption_power + power.grid_export_power + power.battery_charge_power + power.ev_power
        assert abs(energy_in - energy_out) < 1, f"Balance off: in={energy_in}, out={energy_out}"


# ════════════════════════════════════════════
# EV charger control pipeline
# ════════════════════════════════════════════

class TestChargerControlPipeline:
    """Test EV charger current control for all control patterns.

    Two methods: service call (KEBA, Easee, Zaptec) vs number entity
    (Wallbox, go-eCharger, ChargePoint, Heidelberg, OpenWB, OCPP, Ohme,
    Peblar, V2C, Blue Current, OpenEVSE, Alfen).
    Two power units: W (most) vs kW (KEBA, Easee, Wallbox, Ohme, Alfen).
    """

    @pytest.mark.asyncio
    async def test_service_control_keba(self):
        """KEBA: service call keba.set_current with 'current' param."""
        from custom_components.solar_energy_management.devices.base import CurrentControlDevice

        hass = MagicMock()
        hass.services = MagicMock()
        hass.services.async_call = AsyncMock()

        device = CurrentControlDevice(
            hass=hass, device_id="ev", name="KEBA",
            priority=1, min_current=6, max_current=32, phases=3, voltage=230,
            power_entity_id="sensor.keba_power",
            charger_service="keba.set_current",
            charger_service_entity_id="binary_sensor.keba_plug",
            current_entity_id=None,
        )
        await device._set_current(16)

        hass.services.async_call.assert_called_once()
        call = hass.services.async_call.call_args
        assert call[0][0] == "keba"
        assert call[0][1] == "set_current"
        assert call[0][2]["current"] == 16

    @pytest.mark.asyncio
    async def test_number_control_wallbox(self):
        """Wallbox: number.set_value on max current entity."""
        from custom_components.solar_energy_management.devices.base import CurrentControlDevice

        hass = MagicMock()
        hass.services = MagicMock()
        hass.services.async_call = AsyncMock()

        device = CurrentControlDevice(
            hass=hass, device_id="ev", name="Wallbox",
            priority=1, min_current=6, max_current=32, phases=3, voltage=230,
            power_entity_id="sensor.wallbox_power",
            charger_service=None,
            charger_service_entity_id=None,
            current_entity_id="number.wallbox_max_current",
        )
        await device._set_current(10)

        hass.services.async_call.assert_called_once()
        call = hass.services.async_call.call_args
        assert call[0][0] == "number"
        assert call[0][1] == "set_value"
        assert call[0][2]["value"] == 10

    @pytest.mark.asyncio
    async def test_service_with_custom_param(self):
        """Easee: service with custom param name 'dynamicChargerCurrent'."""
        from custom_components.solar_energy_management.devices.base import CurrentControlDevice

        hass = MagicMock()
        hass.services = MagicMock()
        hass.services.async_call = AsyncMock()

        device = CurrentControlDevice(
            hass=hass, device_id="ev", name="Easee",
            priority=1, min_current=6, max_current=32, phases=3, voltage=230,
            power_entity_id="sensor.easee_power",
            charger_service="easee.set_charger_dynamic_limit",
            charger_service_entity_id=None,
            current_entity_id=None,
        )
        device.service_param_name = "dynamicChargerCurrent"
        await device._set_current(20)

        call = hass.services.async_call.call_args
        assert call[0][2]["dynamicChargerCurrent"] == 20

    def test_ev_power_kw_conversion(self):
        """Charger reporting power in kW should be converted to W."""
        hass = MagicMock()
        ed = _make_energy_dashboard_config(
            solar_power="sensor.solar",
            grid_import_power="sensor.grid",
        )

        # KEBA reports in kW
        states = {
            "sensor.solar": _state(6000),
            "sensor.grid": _state(-2000),
        }

        reader = _make_reader_with_states(hass, states, ed)

        # Simulate reading an EV power sensor in kW
        kw_state = _state(7.5, unit="kW", device_class="power")
        hass.states.get = lambda eid: kw_state if eid == "sensor.keba_power" else states.get(eid)

        val = reader._read_sensor("sensor.keba_power", "ev")
        assert val == 7500  # Converted from 7.5 kW to 7500 W

    def test_ev_power_w_no_conversion(self):
        """Charger reporting power in W should not be converted."""
        hass = MagicMock()
        reader = SensorReader(hass, {"update_interval": 10})
        reader._sign_vote_warmup = 0

        w_state = _state(4500, unit="W", device_class="power")
        hass.states.get = lambda eid: w_state

        val = reader._read_sensor("sensor.wallbox_power", "ev")
        assert val == 4500  # Already in W

    def test_single_charger_in_list_ev_power_aggregates(self):
        """A SINGLE charger defined through the config-flow ``ev_chargers``
        list (power sensor nested inside the entry, no top-level sensor) must
        still populate fleet ``ev_power``.

        Regression: the fleet-sum used ``len(ev_chargers) > 1``, so a single
        charger-in-list fell through to the empty legacy top-level sensor and
        read ev_power=0. The EV's real draw then masqueraded as a home
        consumption spike and the surplus budget oscillated (charger flap).
        """
        hass = MagicMock()
        ed = _make_energy_dashboard_config(
            solar_power="sensor.solar",
            grid_import_power="sensor.grid",
        )
        states = {
            "sensor.solar": _state(9000),
            "sensor.grid": _state(7000),
            "sensor.keba_p30_charging_power": _state(5.28, unit="kW",
                                                     device_class="power"),
        }
        reader = _make_reader_with_states(hass, states, ed, extra_config={
            "ev_chargers": [{
                "id": "ev_charger",
                "name": "EV Charger",
                "ev_charging_power_sensor": "sensor.keba_p30_charging_power",
            }],
        })
        power = reader.read_power()
        # 5.28 kW → 5280 W, summed for the single charger (not 0).
        assert power.ev_power == pytest.approx(5280, abs=1)
        assert power.ev_power_per_charger.get("ev_charger") == pytest.approx(5280, abs=1)

    @pytest.mark.asyncio
    async def test_number_entity_with_all_charger_brands(self):
        """All number-entity chargers use the same control path."""
        from custom_components.solar_energy_management.devices.base import CurrentControlDevice

        brands = [
            ("Wallbox", "number.wallbox_max_current"),
            ("go-eCharger", "number.goe_amp_current"),
            ("ChargePoint", "number.chargepoint_amperage"),
            ("Heidelberg", "number.heidelberg_current_limit"),
            ("OpenWB", "number.openwb_chargepoint_current"),
            ("OCPP", "number.ocpp_max_current"),
            ("Ohme", "number.ohme_max_current"),
            ("Peblar", "number.peblar_charge_limit"),
            ("V2C Trydan", "number.v2c_intensity"),
            ("OpenEVSE", "number.openevse_max_current"),
            ("Alfen Eve", "number.alfen_max_current"),
            ("Blue Current", "number.bluecurrent_max_current"),
        ]

        for brand, entity in brands:
            hass = MagicMock()
            hass.services = MagicMock()
            hass.services.async_call = AsyncMock()

            device = CurrentControlDevice(
                hass=hass, device_id=f"ev_{brand.lower()}", name=brand,
                priority=1, min_current=6, max_current=32, phases=3, voltage=230,
                power_entity_id=f"sensor.{brand.lower()}_power",
                charger_service=None,
                charger_service_entity_id=None,
                current_entity_id=entity,
            )
            await device._set_current(12)

            assert hass.services.async_call.called, f"{brand} set_current failed"
            call = hass.services.async_call.call_args
            assert call[0][0] == "number", f"{brand} wrong domain: {call[0][0]}"
            assert call[0][1] == "set_value", f"{brand} wrong service: {call[0][1]}"
            assert call[0][2]["value"] == 12, f"{brand} wrong value: {call[0][2]}"


# ════════════════════════════════════════════
# Multi-grid power sensor aggregation
# ════════════════════════════════════════════

class TestMultiGridPipeline:
    """Test full pipeline with multiple grid power sensors.

    Some setups have multiple grid meters (e.g. commercial sites with
    per-phase meters, or dual feed-in points). The Energy Dashboard
    can configure multiple power entries — SEM must sum them.
    """

    def test_two_grid_meters_importing(self):
        """Two grid meters both importing — power is summed."""
        hass = MagicMock()
        ed = _make_energy_dashboard_config(
            solar_power="sensor.solar_power",
            grid_import_power="sensor.grid_meter1",
            grid_import_energy="sensor.grid_import_total",
            grid_export_energy="sensor.grid_export_total",
            battery_power=None,
            grid_power_list=[
                "sensor.grid_meter1",
                "sensor.grid_meter2",
            ],
        )

        states = {
            "sensor.solar_power": _state(3000),
            "sensor.grid_meter1": _state(-800),
            "sensor.grid_meter2": _state(-400),
        }

        reader = _make_reader_with_states(hass, states, ed)
        power = reader.read_power()
        power.calculate_derived()

        # Sum: -800 + -400 = -1200W importing
        assert power.grid_power == -1200
        assert power.grid_import_power == 1200
        assert power.grid_export_power == 0
        assert power.home_consumption_power == 4200  # 3000 + 1200

    def test_two_grid_meters_mixed_direction(self):
        """Two grid meters: one importing, one exporting — net summed."""
        hass = MagicMock()
        ed = _make_energy_dashboard_config(
            solar_power="sensor.solar_power",
            grid_import_power="sensor.grid_meter1",
            grid_import_energy="sensor.grid_import_total",
            grid_export_energy="sensor.grid_export_total",
            battery_power=None,
            grid_power_list=[
                "sensor.grid_meter1",
                "sensor.grid_meter2",
            ],
        )

        states = {
            "sensor.solar_power": _state(5000),
            "sensor.grid_meter1": _state(-1000),  # importing
            "sensor.grid_meter2": _state(400),     # exporting
        }

        reader = _make_reader_with_states(hass, states, ed)
        power = reader.read_power()
        power.calculate_derived()

        # Net: -1000 + 400 = -600W importing
        assert power.grid_power == -600
        assert power.grid_import_power == 600
        assert power.grid_export_power == 0

    def test_three_phase_meters_exporting(self):
        """Three per-phase grid meters all exporting."""
        hass = MagicMock()
        ed = _make_energy_dashboard_config(
            solar_power="sensor.solar_power",
            grid_import_power="sensor.grid_l1",
            grid_import_energy="sensor.grid_import_total",
            grid_export_energy="sensor.grid_export_total",
            battery_power="sensor.battery_power",
            grid_power_list=[
                "sensor.grid_l1",
                "sensor.grid_l2",
                "sensor.grid_l3",
            ],
        )

        states = {
            "sensor.solar_power": _state(9000),
            "sensor.battery_power": _state(0),
            "sensor.grid_l1": _state(1000),   # export
            "sensor.grid_l2": _state(1500),   # export
            "sensor.grid_l3": _state(500),    # export
        }

        reader = _make_reader_with_states(hass, states, ed)
        power = reader.read_power()
        power.calculate_derived()

        # Sum: 1000 + 1500 + 500 = 3000W exporting
        assert power.grid_power == 3000
        assert power.grid_export_power == 3000
        assert power.grid_import_power == 0
        assert power.home_consumption_power == 6000  # 9000 - 3000

    def test_multi_grid_energy_balance(self):
        """Full energy balance with multi-grid + multi-solar + multi-battery."""
        hass = MagicMock()
        ed = _make_energy_dashboard_config(
            solar_power="sensor.inv1_power",
            grid_import_power="sensor.grid_meter1",
            grid_import_energy="sensor.grid_import_total",
            grid_export_energy="sensor.grid_export_total",
            battery_power="sensor.batt1_power",
            solar_power_list=[
                "sensor.inv1_power",
                "sensor.inv2_power",
            ],
            grid_power_list=[
                "sensor.grid_meter1",
                "sensor.grid_meter2",
            ],
            battery_power_list=[
                "sensor.batt1_power",
                "sensor.batt2_power",
            ],
        )

        states = {
            "sensor.inv1_power": _state(4000),
            "sensor.inv2_power": _state(3000),
            "sensor.grid_meter1": _state(500),     # export
            "sensor.grid_meter2": _state(300),     # export
            "sensor.batt1_power": _state(1000),    # charging
            "sensor.batt2_power": _state(500),     # charging
        }

        reader = _make_reader_with_states(hass, states, ed)
        power = reader.read_power()
        power.calculate_derived()

        # Solar: 4000 + 3000 = 7000
        assert power.solar_power == 7000
        # Grid: 500 + 300 = 800 export
        assert power.grid_power == 800
        assert power.grid_export_power == 800
        # Battery: 1000 + 500 = 1500 charging
        assert power.battery_power == 1500
        assert power.battery_charge_power == 1500
        # Home: 7000 - 800 - 1500 = 4700
        assert power.home_consumption_power == 4700

        # Energy balance must hold
        energy_in = power.solar_power + power.grid_import_power + power.battery_discharge_power
        energy_out = power.home_consumption_power + power.grid_export_power + power.battery_charge_power + power.ev_power
        assert abs(energy_in - energy_out) < 1, f"Balance off: in={energy_in}, out={energy_out}"

    def test_single_grid_sensor_backward_compat(self):
        """Single grid sensor in list — same behavior as before."""
        hass = MagicMock()
        ed = _make_energy_dashboard_config(
            solar_power="sensor.solar_power",
            grid_import_power="sensor.grid_power",
            battery_power=None,
            grid_power_list=["sensor.grid_power"],
        )

        states = {
            "sensor.solar_power": _state(5000),
            "sensor.grid_power": _state(-750),
        }

        reader = _make_reader_with_states(hass, states, ed)
        power = reader.read_power()

        # Single sensor in list (len==1) falls through to scalar ed.grid_import_power path
        assert power.grid_power == -750


# ════════════════════════════════════════════
# Issue #166: startup-race regression tests
# ════════════════════════════════════════════

class TestSplitGridStartupRace:
    """Regressions for the v1.5.x re-report of issue #166.

    The v1.4.6-beta.2 same-device filter only works when the grid energy
    sensor's device is resolvable. If DSMR is still loading at first refresh,
    _get_device_for_entity returns None and the any-device fallback picks the
    wrong sensor (e.g. heat pump). These tests assert the low-confidence pick
    is not permanently cached and that invalidation re-runs discovery.
    """

    def _meter_registry_mock(self):
        """Registry mock where meter sensors resolve to meter_device, others to other."""
        from unittest.mock import MagicMock as _MM
        registry = _MM()

        def _get(entity_id):
            entry = _MM()
            if "electricity_meter" in entity_id:
                entry.device_id = "meter_device"
            elif "heat_pump" in entity_id:
                entry.device_id = "heatpump_device"
            else:
                entry.device_id = None
            return entry

        registry.async_get = _get
        return registry

    def test_lowconf_pick_is_not_permanently_cached(self):
        """Any-device pick must be re-evaluated each cycle so a late meter wins."""
        from unittest.mock import patch, MagicMock as _MM
        hass = MagicMock()
        ed = _make_energy_dashboard_config(
            solar_power="sensor.growatt_solar_power",
            grid_import_power=None,
            grid_import_energy="sensor.electricity_meter_energy_consumption_tariff_1",
            grid_export_energy="sensor.electricity_meter_energy_production_tariff_1",
            battery_power=None,
        )

        # Phase 1: DSMR not loaded yet — grid energy sensor has no device entry,
        # only a heat pump's power_consumption is visible.
        phase1_states = {
            "sensor.growatt_solar_power": _state(5000),
            "sensor.heat_pump_power_consumption": _state(2000, device_class="power"),
        }

        phase1_registry = _MM()
        phase1_registry.async_get = lambda eid: None  # nothing resolvable yet

        reader = _make_reader_with_states(hass, phase1_states, ed)

        with patch(
            "custom_components.solar_energy_management.coordinator.sensor_reader.er.async_get",
            return_value=phase1_registry,
        ):
            reader.read_power()

        # Wrong pick — heat pump matched via any-device fallback
        assert reader._split_grid_discovery["import"] == "sensor.heat_pump_power_consumption"
        assert reader._split_grid_discovery["confidence"] == "any-device"

        # Phase 2: DSMR is now registered. Without re-discovery the wrong pick
        # would persist. With confidence-tiered cache the read re-runs discovery
        # and the same-device meter wins.
        phase2_states = {
            "sensor.growatt_solar_power": _state(5000),
            "sensor.heat_pump_power_consumption": _state(2000, device_class="power"),
            "sensor.electricity_meter_power_consumption": _state(0, device_class="power"),
            "sensor.electricity_meter_power_production": _state(3000, device_class="power"),
            "sensor.electricity_meter_energy_consumption_tariff_1": _state(150, "kWh"),
            "sensor.electricity_meter_energy_production_tariff_1": _state(200, "kWh"),
        }
        # Re-mock hass with phase2 states (preserves the SensorReader instance)
        def _get2(entity_id):
            return phase2_states.get(entity_id)

        def _async_all2(domain=None):
            out = []
            for eid, st in phase2_states.items():
                m = _MM()
                m.entity_id = eid
                m.state = st.state
                m.attributes = st.attributes
                if domain is None or eid.startswith(f"{domain}."):
                    out.append(m)
            return out

        hass.states.get = _get2
        hass.states.async_all = _async_all2

        with patch(
            "custom_components.solar_energy_management.coordinator.sensor_reader.er.async_get",
            return_value=self._meter_registry_mock(),
        ):
            reader.read_power()

        assert reader._split_grid_discovery["import"] == "sensor.electricity_meter_power_consumption"
        assert reader._split_grid_discovery["export"] == "sensor.electricity_meter_power_production"
        assert reader._split_grid_discovery["confidence"] == "same-device"

    def test_same_device_pick_is_sticky(self):
        """Once same-device confidence is reached, subsequent reads reuse it."""
        from unittest.mock import patch
        hass = MagicMock()
        ed = _make_energy_dashboard_config(
            solar_power="sensor.growatt_solar_power",
            grid_import_power=None,
            grid_import_energy="sensor.electricity_meter_energy_consumption_tariff_1",
            grid_export_energy="sensor.electricity_meter_energy_production_tariff_1",
            battery_power=None,
        )
        states = {
            "sensor.growatt_solar_power": _state(5000),
            "sensor.electricity_meter_power_consumption": _state(0, device_class="power"),
            "sensor.electricity_meter_power_production": _state(3000, device_class="power"),
            "sensor.electricity_meter_energy_consumption_tariff_1": _state(150, "kWh"),
            "sensor.electricity_meter_energy_production_tariff_1": _state(200, "kWh"),
        }
        reader = _make_reader_with_states(hass, states, ed)

        with patch(
            "custom_components.solar_energy_management.coordinator.sensor_reader.er.async_get",
            return_value=self._meter_registry_mock(),
        ):
            reader.read_power()
            # If we now break the registry, a sticky same-device cache should
            # keep the previous pick (discovery must NOT re-run).
            reader.hass = hass  # keep states
            reader.read_power()

        assert reader._split_grid_discovery["confidence"] == "same-device"
        assert reader._split_grid_discovery["import"] == "sensor.electricity_meter_power_consumption"

    def test_invalidate_split_grid_cache_forces_rediscovery(self):
        """invalidate_split_grid_cache() resets the dict so next read re-runs discovery."""
        from unittest.mock import patch
        hass = MagicMock()
        ed = _make_energy_dashboard_config(
            solar_power="sensor.growatt_solar_power",
            grid_import_power=None,
            grid_import_energy="sensor.electricity_meter_energy_consumption_tariff_1",
            grid_export_energy="sensor.electricity_meter_energy_production_tariff_1",
            battery_power=None,
        )
        states = {
            "sensor.growatt_solar_power": _state(5000),
            "sensor.electricity_meter_power_consumption": _state(0, device_class="power"),
            "sensor.electricity_meter_power_production": _state(3000, device_class="power"),
            "sensor.electricity_meter_energy_consumption_tariff_1": _state(150, "kWh"),
            "sensor.electricity_meter_energy_production_tariff_1": _state(200, "kWh"),
        }
        reader = _make_reader_with_states(hass, states, ed)

        with patch(
            "custom_components.solar_energy_management.coordinator.sensor_reader.er.async_get",
            return_value=self._meter_registry_mock(),
        ):
            reader.read_power()
            assert reader._split_grid_discovery["confidence"] == "same-device"

            reader.invalidate_split_grid_cache()
            assert reader._split_grid_discovery["confidence"] is None
            assert reader._split_grid_discovery["import"] is None

            # Next read re-discovers
            reader.read_power()
            assert reader._split_grid_discovery["confidence"] == "same-device"
            assert reader._split_grid_discovery["import"] == "sensor.electricity_meter_power_consumption"

    @pytest.mark.parametrize("confidence", ["any-device", "same-device"])
    def test_the_self_heal_leaves_a_found_pair_alone(self, confidence):
        """(#1215) A found pair reads export minus import, so its sign is set
        by the pair. The self-heal used to wait 3 rounds on an any-device
        pick (#166) and then flip it; now it never flips a pair, at any
        confidence. A name-only pick is read once the counters prove it
        (#947), and reads 0 W (no heal) until then."""
        from custom_components.solar_energy_management.coordinator.coordinator import (
            SEMCoordinator,
        )
        ed = _make_energy_dashboard_config(
            solar_power="sensor.solar", grid_import_power=None, battery_power=None)
        states = {
            "sensor.solar": _state(1000),
            "sensor.grid_in_w": _state(0, device_class="power"),
            "sensor.grid_out_w": _state(2000, device_class="power"),
            "sensor.grid_import_total": _state(10, "kWh"),
            "sensor.grid_export_total": _state(20, "kWh"),
        }
        reader = _make_reader_with_states(MagicMock(), states, ed)
        reader._split_grid_discovery.update({
            "import": "sensor.grid_in_w", "export": "sensor.grid_out_w",
            "confidence": confidence})
        reader._split_grid_scan_due = lambda disc: False
        reader._corroborate_split_grid = lambda *a: True
        coord = SEMCoordinator.__new__(SEMCoordinator)
        coord._sensor_reader = reader
        coord._negative_balance_count = 0
        for _ in range(18 * 4):          # 12 min of a -1000 W balance
            power = reader.read_power()
            assert power.solar_power == 1000 and power.grid_power != 0
            if coord._check_sign_flip(power):
                power = reader.read_power()
        assert power.grid_power == 2000           # export stays export
        assert reader._grid_sign_inverted is False


class TestSplitGridCombinedGuard:
    """Combined-grid users should not get spurious _on_new_sensor refreshes."""

    def test_combined_grid_user_not_in_split_grid_mode(self):
        """Reader with combined grid_import_power never sets _uses_split_grid."""
        hass = MagicMock()
        ed = _make_energy_dashboard_config(
            solar_power="sensor.inverter_power",
            grid_import_power="sensor.grid_power",
            battery_power="sensor.battery_power",
        )
        states = {
            "sensor.inverter_power": _state(5000),
            "sensor.grid_power": _state(-2000),
            "sensor.battery_power": _state(0),
        }
        reader = _make_reader_with_states(hass, states, ed)
        reader.read_power()

        assert reader._uses_split_grid is False

    def test_split_grid_user_sets_flag(self):
        """Reader entering split-grid discovery sets _uses_split_grid."""
        from unittest.mock import patch
        hass = MagicMock()
        ed = _make_energy_dashboard_config(
            solar_power="sensor.growatt_solar_power",
            grid_import_power=None,
            grid_import_energy="sensor.electricity_meter_energy_consumption_tariff_1",
            grid_export_energy="sensor.electricity_meter_energy_production_tariff_1",
            battery_power=None,
        )
        states = {
            "sensor.growatt_solar_power": _state(5000),
            "sensor.electricity_meter_power_consumption": _state(0, device_class="power"),
            "sensor.electricity_meter_power_production": _state(3000, device_class="power"),
            "sensor.electricity_meter_energy_consumption_tariff_1": _state(150, "kWh"),
            "sensor.electricity_meter_energy_production_tariff_1": _state(200, "kWh"),
        }
        reader = _make_reader_with_states(hass, states, ed)

        registry = MagicMock()
        registry.async_get = lambda eid: None

        with patch(
            "custom_components.solar_energy_management.coordinator.sensor_reader.er.async_get",
            return_value=registry,
        ):
            reader.read_power()

        assert reader._uses_split_grid is True


class TestSplitGridDiagnostics:
    """Diagnostics output includes split-grid discovery state."""

    def test_diagnostics_includes_split_grid_discovery(self):
        """The split_grid_discovery dict is surfaced in diagnostics."""
        from unittest.mock import patch
        hass = MagicMock()
        ed = _make_energy_dashboard_config(
            solar_power="sensor.growatt_solar_power",
            grid_import_power=None,
            grid_import_energy="sensor.electricity_meter_energy_consumption_tariff_1",
            grid_export_energy="sensor.electricity_meter_energy_production_tariff_1",
            battery_power=None,
        )
        states = {
            "sensor.growatt_solar_power": _state(5000),
            "sensor.electricity_meter_power_consumption": _state(0, device_class="power"),
            "sensor.electricity_meter_power_production": _state(3000, device_class="power"),
            "sensor.electricity_meter_energy_consumption_tariff_1": _state(150, "kWh"),
            "sensor.electricity_meter_energy_production_tariff_1": _state(200, "kWh"),
        }
        reader = _make_reader_with_states(hass, states, ed)

        registry = MagicMock()
        registry.async_get = lambda eid: None

        with patch(
            "custom_components.solar_energy_management.coordinator.sensor_reader.er.async_get",
            return_value=registry,
        ):
            reader.read_power()

        disc = reader._split_grid_discovery
        assert "import" in disc
        assert "export" in disc
        assert "confidence" in disc
        assert disc["confidence"] in ("same-device", "any-device")
        assert disc["import"] is not None


# ════════════════════════════════════════════
# #461: split-grid pick stability — any-device picks must not flip
# while the held picks still resolve
# ════════════════════════════════════════════

class TestSplitGridPickStability:
    """Any-device discovery re-runs while there's no same-device lock, but
    fresh picks are only ADOPTED when there's no working pick yet, the new
    match is a same-device upgrade, or a held pick went unavailable.
    Unconditional adoption let a flicker in HA's state-list iteration order
    swap import/export mid-run — inverting the computed grid_power sign
    (#461, Growatt 'sometimes works, sometimes inverted')."""

    def _reader(self):
        hass = MagicMock()
        ed = _make_energy_dashboard_config(
            solar_power="sensor.growatt_solar_power",
            grid_import_power=None,
            grid_import_energy="sensor.mix_import_from_grid_today",
            grid_export_energy="sensor.mix_export_to_grid_today",
            battery_power=None,
        )
        states = {
            "sensor.growatt_solar_power": _state(3000),
            "sensor.mix_import_from_grid": _state(500, device_class="power"),
            "sensor.mix_export_to_grid": _state(0, device_class="power"),
        }
        reader = _make_reader_with_states(hass, states, ed)
        return reader, states

    def test_held_picks_survive_flipped_rediscovery(self):
        """A re-discovery returning swapped roles must NOT be adopted."""
        reader, states = self._reader()
        reader.read_power()
        disc = reader._split_grid_discovery
        first = (disc["import"], disc["export"])
        assert disc["import"] is not None
        disc["confidence"] = "any-device"  # ensure the re-discovery branch runs

        with patch.object(
            reader, "_discover_split_grid_power",
            return_value=(
                "sensor.mix_export_to_grid", "sensor.mix_import_from_grid",
                "any-device",
            ),
        ):
            reader.read_power()

        assert (disc["import"], disc["export"]) == first, (
            "#461 regression: a state-list flicker swapped the split-grid "
            "import/export picks mid-run even though the held picks still "
            "resolved — this inverts the computed grid sign."
        )

    def test_same_device_upgrade_is_adopted(self):
        """A same-device match is deterministic — upgrade is allowed."""
        reader, states = self._reader()
        reader.read_power()
        disc = reader._split_grid_discovery
        disc["confidence"] = "any-device"
        states["sensor.meter_import"] = _state(400, device_class="power")
        states["sensor.meter_export"] = _state(0, device_class="power")

        with patch.object(
            reader, "_discover_split_grid_power",
            return_value=("sensor.meter_import", "sensor.meter_export", "same-device"),
        ):
            reader.read_power()

        assert disc["import"] == "sensor.meter_import"
        assert disc["confidence"] == "same-device"

    def test_unavailable_pick_reopens_adoption(self):
        """When a held pick goes unavailable, re-discovery may adopt anew."""
        reader, states = self._reader()
        reader.read_power()
        disc = reader._split_grid_discovery
        disc["confidence"] = "any-device"
        states["sensor.mix_import_from_grid"].state = "unavailable"
        states["sensor.new_import"] = _state(250, device_class="power")
        states["sensor.new_export"] = _state(0, device_class="power")

        with patch.object(
            reader, "_discover_split_grid_power",
            return_value=("sensor.new_import", "sensor.new_export", "any-device"),
        ):
            reader.read_power()

        assert disc["import"] == "sensor.new_import"

    def test_late_loading_meter_still_discovered(self):
        """#166 contract preserved: with no pick yet, every cycle re-discovers."""
        hass = MagicMock()
        ed = _make_energy_dashboard_config(
            solar_power="sensor.growatt_solar_power",
            grid_import_power=None,
            grid_import_energy="sensor.mix_import_from_grid_today",
            grid_export_energy="sensor.mix_export_to_grid_today",
            battery_power=None,
        )
        states = {"sensor.growatt_solar_power": _state(3000)}
        reader = _make_reader_with_states(hass, states, ed)

        reader.read_power()
        assert reader._split_grid_discovery["import"] is None

        # Meter loads late — next cycle must pick it up
        states["sensor.mix_import_from_grid"] = _state(500, device_class="power")
        states["sensor.mix_export_to_grid"] = _state(0, device_class="power")
        reader.read_power()
        assert reader._split_grid_discovery["import"] == "sensor.mix_import_from_grid"


# ════════════════════════════════════════════
# #461 follow-up: manual grid override validation + observe-only sign audit
# ════════════════════════════════════════════

class TestManualGridAudit:
    """When grid_import/export_power_entity are set explicitly, all sign
    auto-detection is bypassed — a swapped / one-sided / wrong-kind config
    yields a statically inverted grid with zero feedback (RienduPre's #461
    shape: explicit entities configured, no discovery logs, grid shows
    export while importing). The audit compares the manual-computed sign
    against the Energy Dashboard counters and warns on contradiction."""

    def _reader(self, manual_import, manual_export, states):
        hass = MagicMock()
        ed = _make_energy_dashboard_config(
            solar_power="sensor.solar",
            grid_import_power=None,
            grid_import_energy="sensor.grid_import_kwh",
            grid_export_energy="sensor.grid_export_kwh",
            battery_power=None,
        )
        extra = {}
        if manual_import:
            extra["grid_import_power_entity"] = manual_import
        if manual_export:
            extra["grid_export_power_entity"] = manual_export
        reader = _make_reader_with_states(hass, states, ed, extra_config=extra)
        return reader

    def test_swapped_manual_entities_flag_mismatch(self, caplog):
        """Physically importing 1500 W with the two fields swapped → SEM
        computes +1500 (export) while the import counter grows. Five
        consecutive contradictions set the mismatch flag + WARNING."""
        states = {
            "sensor.solar": _state(0),
            "sensor.real_import": _state(1500, device_class="power"),
            "sensor.real_export": _state(0, device_class="power"),
            "sensor.grid_import_kwh": _state(100.0, unit="kWh"),
            "sensor.grid_export_kwh": _state(50.0, unit="kWh"),
        }
        # User swapped the roles: import field → the export meter, etc.
        reader = self._reader("sensor.real_export", "sensor.real_import", states)

        for cycle in range(7):
            states["sensor.grid_import_kwh"] = _state(100.0 + 0.1 * cycle, unit="kWh")
            power = reader.read_power()
            assert power.grid_power == 1500  # statically inverted

        assert reader._manual_grid_mismatch is True
        assert "SWAPPED" in caplog.text
        assert "sensor.real_export" in caplog.text

    def test_correct_manual_entities_stay_clean(self):
        states = {
            "sensor.solar": _state(0),
            "sensor.real_import": _state(1500, device_class="power"),
            "sensor.real_export": _state(0, device_class="power"),
            "sensor.grid_import_kwh": _state(100.0, unit="kWh"),
            "sensor.grid_export_kwh": _state(50.0, unit="kWh"),
        }
        reader = self._reader("sensor.real_import", "sensor.real_export", states)

        for cycle in range(7):
            states["sensor.grid_import_kwh"] = _state(100.0 + 0.1 * cycle, unit="kWh")
            power = reader.read_power()
            assert power.grid_power == -1500  # SEM convention: negative = import

        assert reader._manual_grid_mismatch is False
        assert reader._manual_grid_mismatch_votes == 0

    def test_mismatch_clears_when_agreement_returns(self):
        """After the user fixes the swap (counters and manual sign agree
        again), the flag clears."""
        states = {
            "sensor.solar": _state(0),
            "sensor.real_import": _state(1500, device_class="power"),
            "sensor.real_export": _state(0, device_class="power"),
            "sensor.grid_import_kwh": _state(100.0, unit="kWh"),
            "sensor.grid_export_kwh": _state(50.0, unit="kWh"),
        }
        reader = self._reader("sensor.real_export", "sensor.real_import", states)
        for cycle in range(7):
            states["sensor.grid_import_kwh"] = _state(100.0 + 0.1 * cycle, unit="kWh")
            reader.read_power()
        assert reader._manual_grid_mismatch is True

        # Physical flow reverses to genuine export: the export counter now
        # grows, matching the (still-positive) manual sign — agreement on
        # the next judged cycle clears the flag.
        for cycle in range(2):
            states["sensor.grid_export_kwh"] = _state(50.0 + 0.1 * (cycle + 1), unit="kWh")
            reader.read_power()
        assert reader._manual_grid_mismatch is False

    def test_energy_counter_in_power_field_warns(self, caplog):
        """A kWh counter configured as a manual POWER entity is flagged."""
        states = {
            "sensor.solar": _state(0),
            "sensor.import_counter": _state(5432.1, unit="kWh", device_class="energy"),
            "sensor.real_export": _state(0, device_class="power"),
            "sensor.grid_import_kwh": _state(100.0, unit="kWh"),
            "sensor.grid_export_kwh": _state(50.0, unit="kWh"),
        }
        reader = self._reader("sensor.import_counter", "sensor.real_export", states)
        reader.read_power()
        assert "ENERGY" in caplog.text
        assert "sensor.import_counter" in caplog.text

    def test_one_sided_manual_config_warns(self, caplog):
        """Only one manual entity while both flow counters exist → the
        missing side reads a hard 0 W and that direction can never show."""
        states = {
            "sensor.solar": _state(0),
            "sensor.real_export": _state(800, device_class="power"),
            "sensor.grid_import_kwh": _state(100.0, unit="kWh"),
            "sensor.grid_export_kwh": _state(50.0, unit="kWh"),
        }
        reader = self._reader(None, "sensor.real_export", states)
        power = reader.read_power()
        assert power.grid_power == 800  # permanently one-signed
        assert "Only one manual grid power entity" in caplog.text

    def test_dual_tariff_counters_are_summed(self, caplog):
        """NL DSMR meters split each direction into tarief 1/2 counters that
        can move in different hours. The audit sums the LISTS, so a swap is
        still caught when only the tarief-2 counter is moving."""
        states = {
            "sensor.solar": _state(0),
            "sensor.real_import": _state(1500, device_class="power"),
            "sensor.real_export": _state(0, device_class="power"),
            "sensor.import_t1": _state(100.0, unit="kWh"),
            "sensor.import_t2": _state(200.0, unit="kWh"),
            "sensor.export_t1": _state(50.0, unit="kWh"),
            "sensor.export_t2": _state(30.0, unit="kWh"),
        }
        hass = MagicMock()
        ed = _make_energy_dashboard_config(
            solar_power="sensor.solar",
            grid_import_power=None,
            grid_import_energy="sensor.import_t1",
            grid_export_energy="sensor.export_t1",
            battery_power=None,
        )
        ed.grid_import_energy_list = ["sensor.import_t1", "sensor.import_t2"]
        ed.grid_export_energy_list = ["sensor.export_t1", "sensor.export_t2"]
        # Swapped manual fields, as in the two-counter base case.
        reader = _make_reader_with_states(
            hass, states, ed,
            extra_config={
                "grid_import_power_entity": "sensor.real_export",
                "grid_export_power_entity": "sensor.real_import",
            },
        )

        for cycle in range(7):
            # Only the tarief-2 import counter moves (peak hours).
            states["sensor.import_t2"] = _state(200.0 + 0.1 * cycle, unit="kWh")
            reader.read_power()

        assert reader._manual_grid_mismatch is True


# ════════════════════════════════════════════
# #485 pre-stable review batch (H2/H3/H4/H6)
# ════════════════════════════════════════════

class TestLateExportAdoption:
    """#485 H2: a late-loading export sensor completes a one-sided pick."""

    def _dsmr_setup(self, states):
        hass = MagicMock()
        ed = _make_energy_dashboard_config(
            solar_power="sensor.growatt_solar_power",
            grid_import_power=None,
            grid_import_energy="sensor.electricity_meter_energy_consumption_tariff_1",
            grid_export_energy="sensor.electricity_meter_energy_production_tariff_1",
            battery_power="sensor.sessy_power",
        )
        reader = _make_reader_with_states(hass, states, ed)
        return reader, states

    def test_export_sensor_appearing_later_is_adopted(self):
        states = {
            "sensor.growatt_solar_power": _state(500),
            "sensor.sessy_power": _state(0),
            # Only the consumption (import) side has loaded so far.
            "sensor.electricity_meter_power_consumption": _state(1500, device_class="power"),
            "sensor.electricity_meter_energy_consumption_tariff_1": _state(150, "kWh"),
            "sensor.electricity_meter_energy_production_tariff_1": _state(200, "kWh"),
        }
        reader, states = self._dsmr_setup(states)
        reader.read_power()
        disc = reader._split_grid_discovery
        assert disc["import"] == "sensor.electricity_meter_power_consumption"
        assert disc["export"] is None
        held_import = disc["import"]

        # The production (export) sensor loads on a later cycle. The
        # one-sided re-scan runs at ~6-cycle cadence, so allow a few
        # cycles for the pickup.
        states["sensor.electricity_meter_power_production"] = _state(
            0, device_class="power",
        )
        for _ in range(7):
            reader.read_power()
            if disc["export"]:
                break
        assert disc["export"] == "sensor.electricity_meter_power_production"
        # The held import pick must NOT be re-rolled by the completion.
        assert disc["import"] == held_import

    def test_completed_pair_computes_grid_power(self):
        states = {
            "sensor.growatt_solar_power": _state(5000),
            "sensor.sessy_power": _state(0),
            "sensor.electricity_meter_power_consumption": _state(0, device_class="power"),
            "sensor.electricity_meter_energy_consumption_tariff_1": _state(150, "kWh"),
            "sensor.electricity_meter_energy_production_tariff_1": _state(200, "kWh"),
        }
        reader, states = self._dsmr_setup(states)
        reader.read_power()

        states["sensor.electricity_meter_power_production"] = _state(
            2000, device_class="power",
        )
        power = None
        for _ in range(7):
            power = reader.read_power()
            if reader._split_grid_discovery["export"]:
                power = reader.read_power()
                break
        assert power.grid_power == 2000  # export visible after completion


class TestSplitGridScanThrottle:
    """#485 H3: held healthy picks throttle the full sensor scan."""

    def _reader_with_picks(self, imp="sensor.imp", exp="sensor.exp"):
        hass = MagicMock()
        states = {
            imp: _state(100, device_class="power"),
            exp: _state(0, device_class="power"),
        }
        hass.states.get = lambda eid: states.get(eid)
        reader = SensorReader(hass, {"update_interval": 10})
        reader._sign_vote_warmup = 0
        reader._split_grid_discovery.update(
            {"import": imp, "export": exp, "confidence": "any-device"},
        )
        return reader, states

    def test_two_sided_healthy_picks_scan_periodically(self):
        reader, _ = self._reader_with_picks()
        disc = reader._split_grid_discovery
        assert reader._split_grid_scan_due(disc) is True  # first call seeds
        for _ in range(reader._SPLIT_GRID_UPGRADE_SCAN_CYCLES - 1):
            assert reader._split_grid_scan_due(disc) is False
        assert reader._split_grid_scan_due(disc) is True  # periodic upgrade

    def test_one_sided_pick_scans_on_short_cadence(self):
        reader, _ = self._reader_with_picks()
        disc = reader._split_grid_discovery
        disc["export"] = None
        assert reader._split_grid_scan_due(disc) is True  # seeds countdown
        # Throttled, but on a much shorter cadence than the two-sided
        # upgrade scan — the missing side should be found within ~1 min.
        due_within = [reader._split_grid_scan_due(disc) for _ in range(6)]
        assert any(due_within)

    def test_empty_picks_scan_every_cycle(self):
        reader, _ = self._reader_with_picks()
        disc = reader._split_grid_discovery
        disc["import"] = None
        disc["export"] = None
        assert reader._split_grid_scan_due(disc) is True
        assert reader._split_grid_scan_due(disc) is True

    def test_unavailable_held_pick_scans_immediately(self):
        reader, states = self._reader_with_picks()
        disc = reader._split_grid_discovery
        reader._split_grid_scan_due(disc)  # seed countdown
        states["sensor.imp"] = _state("unavailable")
        states["sensor.imp"].state = "unavailable"
        assert reader._split_grid_scan_due(disc) is True


class TestDualTariffAutoSignVote:
    """#485 H4: the auto sign vote sums dual-tariff counter lists."""

    def _reader(self):
        hass = MagicMock()
        ed = _make_energy_dashboard_config(
            grid_import_energy="sensor.t1_consumption",
            grid_export_energy="sensor.t_production",
        )
        # Dutch dual-tariff: two import counters, one production.
        ed.grid_import_energy_list = [
            "sensor.t1_consumption", "sensor.t2_consumption",
        ]
        ed.grid_export_energy_list = ["sensor.t_production"]
        states = {}
        reader = _make_reader_with_states(hass, states, ed)
        return reader, states

    def test_other_tariff_counter_still_votes(self):
        from custom_components.solar_energy_management.coordinator.types import (
            PowerReadings,
        )
        reader, states = self._reader()

        def set_counters(t1, t2, prod):
            states["sensor.t1_consumption"] = _state(t1, "kWh")
            states["sensor.t2_consumption"] = _state(t2, "kWh")
            states["sensor.t_production"] = _state(prod, "kWh")

        # Tariff 1 counter is FROZEN (other tariff's hours); only
        # tariff 2 moves. Pre-fix the vote read t1 alone → blind.
        set_counters(150.0, 80.0, 200.0)
        reader._detect_grid_sign(PowerReadings(grid_power=800.0))  # baseline
        for step in range(1, 4):
            set_counters(150.0, 80.0 + step * 0.1, 200.0)
            result = reader._detect_grid_sign(PowerReadings(grid_power=800.0))

        # Import grows while power is positive → HA convention → negate.
        assert reader._grid_sign_detected is True
        assert result is True


class TestDeterministicDiscoveryOrder:
    """#485 H6: any-device picks are deterministic across state order."""

    def test_alphabetical_first_match_wins_regardless_of_insertion(self):
        hass = MagicMock()
        ed = _make_energy_dashboard_config(
            solar_power=None,
            grid_import_power=None,
            grid_import_energy="sensor.meter_energy",
            grid_export_energy="sensor.meter_energy_out",
            battery_power=None,
        )
        # Two import-pattern candidates inserted Z-first: an unsorted
        # scan picks Z (insertion order); the sorted scan must pick A.
        states = {
            "sensor.z_grid_import": _state(100, device_class="power"),
            "sensor.a_grid_import": _state(100, device_class="power"),
            "sensor.meter_energy": _state(150, "kWh"),
            "sensor.meter_energy_out": _state(20, "kWh"),
        }
        reader = _make_reader_with_states(hass, states, ed)
        reader._get_device_for_entity = lambda eid: None
        imp, exp, conf = reader._discover_split_grid_power(ed)
        assert imp == "sensor.a_grid_import"


# ════════════════════════════════════════════
# #814: the README-claimed brands the matrix ratchet found untested.
# Sungrow (Pattern A) and Tesla Powerwall (Pattern B) have house-known
# conventions; the ha-solarman trio (Deye/Sofar/Solis) stays in the
# ratchet's shrink-only allowlist until a reporter export shows their signs.
# ════════════════════════════════════════════

class TestSungrowCombined:
    """Sungrow (Pattern A: grid +=export, battery +=charge — SEM convention)."""

    def test_sungrow_exporting_charging(self):
        hass = MagicMock()
        ed = _make_energy_dashboard_config(
            solar_power="sensor.sungrow_total_dc_power",
            grid_import_power="sensor.sungrow_export_power",
            battery_power="sensor.sungrow_battery_power",
        )
        states = {
            "sensor.sungrow_total_dc_power": _state(7000),
            "sensor.sungrow_export_power": _state(2500),   # +2.5kW = export
            "sensor.sungrow_battery_power": _state(1500),  # +1.5kW = charge
        }
        reader = _make_reader_with_states(hass, states, ed)
        power = reader.read_power()
        power.calculate_derived()
        assert power.grid_export_power == 2500
        assert power.battery_charge_power == 1500
        assert power.home_consumption_power == 3000   # 7000 - 2500 - 1500

    def test_sungrow_importing_discharging(self):
        hass = MagicMock()
        ed = _make_energy_dashboard_config(
            solar_power="sensor.sungrow_total_dc_power",
            grid_import_power="sensor.sungrow_export_power",
            battery_power="sensor.sungrow_battery_power",
        )
        states = {
            "sensor.sungrow_total_dc_power": _state(500),
            "sensor.sungrow_export_power": _state(-1200),  # -1.2kW = import
            "sensor.sungrow_battery_power": _state(-800),  # -0.8kW = discharge
        }
        reader = _make_reader_with_states(hass, states, ed)
        power = reader.read_power()
        power.calculate_derived()
        assert power.grid_import_power == 1200
        assert power.battery_discharge_power == 800
        assert power.home_consumption_power == 2500   # 500 + 1200 + 800


class TestTeslaPowerwallCombined:
    """Tesla Powerwall (Pattern B: grid +=import, battery +=discharge)."""

    def test_powerwall_importing_discharging(self):
        hass = MagicMock()
        ed = _make_energy_dashboard_config(
            solar_power="sensor.powerwall_solar_now",
            grid_import_power="sensor.powerwall_site_now",
            battery_power="sensor.powerwall_battery_now",
        )
        states = {
            "sensor.powerwall_solar_now": _state(1000),
            "sensor.powerwall_site_now": _state(2000),     # +2kW = IMPORT (B)
            "sensor.powerwall_battery_now": _state(1500),  # +1.5kW = DISCHARGE (B)
        }
        reader = _make_reader_with_states(hass, states, ed)
        # Pattern B: grid +=import, battery +=discharge — both opposite of SEM
        reader._grid_sign_inverted = True
        reader._battery_sign_inverted = {reader._FLEET_BID: True}
        reader._grid_sign_detected = True
        reader._battery_sign_detected = {reader._FLEET_BID: True}
        power = reader.read_power()
        power.calculate_derived()
        assert power.grid_import_power == 2000
        assert power.battery_discharge_power == 1500
        assert power.home_consumption_power == 4500   # 1000 + 2000 + 1500

    def test_powerwall_exporting_charging(self):
        hass = MagicMock()
        ed = _make_energy_dashboard_config(
            solar_power="sensor.powerwall_solar_now",
            grid_import_power="sensor.powerwall_site_now",
            battery_power="sensor.powerwall_battery_now",
        )
        states = {
            "sensor.powerwall_solar_now": _state(8000),
            "sensor.powerwall_site_now": _state(-3000),    # -3kW = EXPORT (B)
            "sensor.powerwall_battery_now": _state(-2000), # -2kW = CHARGE (B)
        }
        reader = _make_reader_with_states(hass, states, ed)
        # Pattern B: grid +=import, battery +=discharge — both opposite of SEM
        reader._grid_sign_inverted = True
        reader._battery_sign_inverted = {reader._FLEET_BID: True}
        reader._grid_sign_detected = True
        reader._battery_sign_detected = {reader._FLEET_BID: True}
        power = reader.read_power()
        power.calculate_derived()
        assert power.grid_export_power == 3000
        assert power.battery_charge_power == 2000
        assert power.home_consumption_power == 3000   # 8000 - 3000 - 2000


# ════════════════════════════════════════════
# EG4 Web Monitor (#810): grid +=import, battery +=charge (Pattern D)
# ════════════════════════════════════════════

class TestEG4WebMonitorPipeline:
    """The entity ids, units and signs of a real eg4_web_monitor install.

    The integration computes grid_power as power_to_user − power_to_grid, so
    a positive reading is IMPORT. Its battery_power is positive while
    charging. Read through a plain Grid power pick, no Energy Dashboard.
    """

    SOLAR = "sensor.flexboss21_pv_total_power"
    GRID = "sensor.flexboss21_grid_power"
    BATT = "sensor.flexboss21_battery_power"
    SOC = "sensor.flexboss21_state_of_charge"

    def _first_read(self, solar, grid, battery, soc=60):
        hass = MagicMock()
        states = {
            self.SOLAR: _state(solar, device_class="power"),
            self.GRID: _state(grid, device_class="power"),
            self.BATT: _state(battery, device_class="power"),
            self.SOC: _state(soc, unit="%", device_class="battery"),
        }
        reader = _make_reader_with_states(
            hass, states, None,
            {"solar_production_sensor": self.SOLAR,
             "grid_power_sensor": self.GRID,
             "battery_power_sensor": self.BATT,
             "battery_soc_sensor": self.SOC})
        reader._entity_owner = lambda _eid: ("eg4_web_monitor", None)
        power = reader.read_power()
        power.calculate_derived()
        return power

    def test_importing_at_night_reads_import_on_the_first_cycle(self):
        power = self._first_read(solar=0, grid=1500, battery=0)
        assert power.grid_import_power == 1500
        assert power.grid_export_power == 0
        assert power.home_consumption_power == 1500

    def test_exporting_reads_export(self):
        # +4000 W of sun, 2500 W leaves: the integration says −2500
        power = self._first_read(solar=4000, grid=-2500, battery=0)
        assert power.grid_export_power == 2500
        assert power.home_consumption_power == 1500

    def test_charging_the_pack_from_the_sun_closes_the_balance(self):
        power = self._first_read(solar=4000, grid=500, battery=2000)
        assert power.battery_charge_power == 2000
        assert power.grid_import_power == 500
        assert power.home_consumption_power == 4000 + 500 - 2000

    def test_discharging_evening_closes_the_balance(self):
        power = self._first_read(solar=0, grid=0, battery=-1500)
        assert power.battery_discharge_power == 1500
        assert power.home_consumption_power == 1500

    def test_without_the_seed_the_first_cycle_reads_it_backwards(self, monkeypatch):
        """The control: unseeded, +1500 W import is SEM's export until the
        solar swings have voted — the reason the seed exists."""
        from custom_components.solar_energy_management.coordinator import (
            sensor_reader as sr,
        )
        table = dict(sr.PLATFORM_GRID_SIGN_INVERT)
        table.pop("eg4_web_monitor")
        monkeypatch.setattr(sr, "PLATFORM_GRID_SIGN_INVERT", table)
        power = self._first_read(solar=0, grid=1500, battery=0)
        assert power.grid_export_power == 1500
