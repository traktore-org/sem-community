"""Small detection helpers answer "nothing" on input they cannot use (#1523).

Proves, for ``hardware_detection``:
* a charger config that is no dict has no entities; no Home Assistant
  means no power sensors, no outdoor sensors and no weather entities;
* a CO2 sensor in a unit that is no CO2 unit is not read, and a forecast
  row without a time or without a number is skipped;
* an entity's evidence says "disabled" and survives a state it cannot read;
* box names are replaced inside tuples too, and a broken service-data text
  is left as it is;
* without a registry there is no entry and no circuit, and a charger with
  no phase service shares nothing.

And for ``energy_plan_assembly.plan_no_sale``: a host that cannot keep the
answer still gets it, and a saved signature that is no list reads as "the
plan plans the sale".
"""
from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace

from custom_components.solar_energy_management import hardware_detection as hd
from custom_components.solar_energy_management.coordinator.energy_plan_assembly import (
    plan_no_sale,
)


def _state(value, **attrs):
    return SimpleNamespace(state=str(value), attributes=attrs)


def _hass_without_registry():
    return SimpleNamespace(data={}, states=SimpleNamespace(
        get=lambda entity_id: None, async_all=lambda domain=None: []))


# ── nothing to look at ────────────────────────────────────────────────────

class TestNothingToLookAt:
    def test_a_charger_config_that_is_no_dict_points_at_nothing(self):
        assert hd.charger_entity_ids("ev_charger_1") == set()
        assert hd.charger_entity_ids(None) == set()

    def test_without_home_assistant_nothing_is_found(self):
        assert hd.power_sensor_ids(None) == []
        assert hd.find_outdoor_temperature_sensors(None) == []
        assert hd.weather_entities(None) == []

    def test_an_empty_hint_names_no_part_of_an_entity_id(self):
        assert hd._name_hit("button.box_start", "") is False
        assert hd._name_hit("button.box_start", "start") is True

    def test_a_number_that_is_not_listed_is_no_stored_setting(self):
        entries = [SimpleNamespace(entity_id="number.box_max",
                                   entity_category="config")]
        assert hd._is_stored_setting(entries, "number.other") is False
        assert hd._is_stored_setting(entries, "number.box_max") is True


# ── CO2 and temperature ───────────────────────────────────────────────────

class TestSignals:
    def test_no_series_in_attributes_that_are_no_dict(self):
        assert hd.series_attribute(["forecast"]) is None

    def test_a_sensor_in_another_unit_is_no_co2_reading(self):
        assert hd.read_co2_intensity_kg(
            _state(250, unit_of_measurement="W")) is None
        # the control: grams per kWh become kg
        assert hd.read_co2_intensity_kg(
            _state(250, unit_of_measurement="gCO2/kWh")) == 0.25

    def test_forecast_rows_without_a_time_or_a_number_are_skipped(self):
        attrs = {"forecast": [
            {"value": 120.0},                                   # no time
            {"start": "2026-12-31T10:00:00+00:00", "value": "high"},
            {"start": "2026-12-31T11:00:00+00:00", "value": 95.5},
        ]}

        rows = hd.parse_co2_forecast_rows(attrs, "forecast")

        assert rows == [
            (datetime(2026, 12, 31, 11, tzinfo=timezone.utc), 95.5)]

    def test_no_state_is_no_temperature(self):
        assert hd.temperature_c(None) is None
        assert hd.temperature_c(
            _state(4.5, unit_of_measurement="°C")) == 4.5


# ── evidence and redaction ────────────────────────────────────────────────

class TestEvidence:
    def test_a_disabled_entity_says_so(self):
        entry = SimpleNamespace(entity_id="sensor.box_power",
                                original_device_class="power",
                                disabled_by="user")
        got = hd.entity_evidence(entry)
        assert got["disabled"] is True
        assert got["device_class"] == "power"

    def test_a_state_that_cannot_be_read_is_left_out(self):
        entry = SimpleNamespace(entity_id="sensor.box_status",
                                original_device_class=None)

        def _boom(entity_id):
            raise RuntimeError("state machine gone")

        got = hd.entity_evidence(entry, _boom)

        assert "state" not in got
        assert got["entity"] == "sensor.box_status"

    def test_box_names_are_replaced_inside_tuples(self):
        report = {"chargers": ({"charger_name": "Garage Left"},
                               ("Garage Left", 16)),
                  "ev_service_data": "{not json"}

        got = hd.redact_box_names(report)

        assert got == {"chargers": ({"charger_name": "box_1"},
                                    ("box_1", 16)),
                       "ev_service_data": "{not json"}


# ── phase circuits ────────────────────────────────────────────────────────

class TestPhaseCircuits:
    def test_without_a_registry_an_entity_has_no_entry(self):
        assert hd._registry_entry(
            _hass_without_registry(), "sensor.box_power") is None

    def test_a_charger_without_a_device_id_names_no_circuit(self):
        hass = _hass_without_registry()
        assert hd.phase_circuit_key(hass, SimpleNamespace()) is None
        assert hd.phase_circuit_key(
            None, SimpleNamespace(service_device_id="abc")) is None

    def test_without_a_registry_the_circuit_is_unknown(self):
        device = SimpleNamespace(service_device_id="abc")
        assert hd.phase_circuit_key(_hass_without_registry(), device) is None

    def test_a_charger_without_a_phase_service_shares_nothing(self):
        other = SimpleNamespace(charger_service="zaptec.limit_current",
                                name="Second box")
        device = SimpleNamespace(phase_service=None)
        assert hd.shared_phase_circuit(
            _hass_without_registry(), device, [device, other]) is None

    def test_two_chargers_of_one_integration_with_unknown_circuits_share(self):
        """The control: unknown counts as shared, and the reason names it."""
        hass = _hass_without_registry()
        device = SimpleNamespace(phase_service="zaptec.limit_current",
                                 service_device_id="abc")
        other = SimpleNamespace(charger_service="zaptec.limit_current",
                                phase_service=None, name="Second box",
                                service_device_id="def")

        why = hd.shared_phase_circuit(hass, device, [device, other])

        assert "Second box" in why
        assert "zaptec.limit_current limits the whole circuit" in why


# ── does the plan leave the sale out? ─────────────────────────────────────

class _KeepsNothing:
    """A host that answers but takes no attribute."""

    __slots__ = ("answer",)

    def __init__(self, answer):
        object.__setattr__(self, "answer", answer)

    def __setattr__(self, name, value):
        raise AttributeError(name)

    def _sale_command_set(self, power):
        return self.answer


class TestPlanNoSale:
    def test_a_host_that_keeps_nothing_still_gets_the_answer(self):
        assert plan_no_sale(_KeepsNothing(False)) is True
        assert plan_no_sale(_KeepsNothing(True)) is False

    def test_a_saved_signature_that_is_no_list_plans_the_sale(self):
        host = SimpleNamespace(_plan_ev_conn_sig=42)
        assert plan_no_sale(host) is False

    def test_the_saved_plan_says_what_it_was_made_with(self):
        host = SimpleNamespace(
            _plan_ev_conn_sig=(("ev", "box", True), ("no_sale", True)))
        assert plan_no_sale(host) is True
