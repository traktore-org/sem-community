"""The sensor reader answers "do not know" instead of raising (#1523).

Proves, on a Home Assistant that has no registry and whose state machine
may fail:
* the small rules that say what a battery level or size sensor is;
* every registry question (device, unit, model, owner, forecast, split
  meter name) answers None/False and the read goes on;
* "did it report lately" needs a stamp it can do sums with, and one fresh
  sibling is enough;
* a helper's source entities are found in nested lists, never deeper than
  the cap, and a candidate that cannot be read is skipped;
* the night rules of the solar read never raise;
* the sign diagnostics give "unknown" when a lookup fails.

Signs as SEM has them: grid − import / + export, battery − discharge /
+ charge.
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from custom_components.solar_energy_management.coordinator import (
    sensor_reader as sr,
)
from custom_components.solar_energy_management.coordinator.sensor_reader import (
    SensorReader,
)

LOG = sr.__name__


class _States:
    """A state registry; an entity set to an exception raises on read."""

    def __init__(self, mapping=None):
        self.m = dict(mapping or {})

    def get(self, entity_id):
        value = self.m.get(entity_id)
        if isinstance(value, Exception):
            raise value
        return value

    def async_all(self, domain=None):
        return [s for eid, s in self.m.items()
                if not isinstance(s, Exception)
                and (domain is None or eid.startswith(f"{domain}."))]


def _state(value, **attrs):
    stamps = {k: attrs.pop(k) for k in ("last_reported", "last_updated")
              if k in attrs}
    return SimpleNamespace(state=str(value), attributes=attrs, **stamps)


class _ConfigEntries:
    def __init__(self, error=None):
        self.error = error

    def async_get_entry(self, entry_id):
        if self.error is not None:
            raise self.error
        return None


def _hass(states=None, *, entries_error=None):
    """No registry at all: every registry lookup on it raises."""
    return SimpleNamespace(states=_States(states), data={},
                           config_entries=_ConfigEntries(entries_error))


def _reader(states=None, config=None, **kw):
    return SensorReader(_hass(states, **kw),
                        {"update_interval": 10, **(config or {})})


# ── module rules ──────────────────────────────────────────────────────────

class TestSocAndSizeRules:
    def test_a_sensor_with_a_unit_or_a_class_is_no_unitless_level(self):
        assert sr._soc_unitless_level("sensor.pack_soc", None, "%") is False
        assert sr._soc_unitless_level(
            "sensor.pack_soc", "battery", None) is False
        # the control: no unit, no class, a whole SOC word
        assert sr._soc_unitless_level("sensor.pack_soc", None, None) is True

    def test_a_picked_level_sensor_without_a_registry_counts_while_starting(
        self,
    ):
        from homeassistant.core import CoreState

        hass = _hass()
        hass.state = CoreState.starting
        assert sr._picked_soc_present(hass, "sensor.pack_soc") is True
        hass.state = CoreState.running
        assert sr._picked_soc_present(hass, "sensor.pack_soc") is False

    @pytest.mark.parametrize("state, expected", [
        (None, None),
        (_state("unavailable"), None),
        (_state("big", unit_of_measurement="kWh"), None),
        (_state(0, unit_of_measurement="kWh"), None),
        (_state(-5, unit_of_measurement="kWh"), None),
        (_state(10.5, unit_of_measurement="kWh"), 10.5),
        (_state(9600), 9.6),                    # no unit, over 500: Wh
        (_state(80, unit_of_measurement="%"), None),
    ])
    def test_the_size_read_off_one_state(self, state, expected):
        assert sr._capacity_kwh_of_state(state) == expected


# ── no registry ───────────────────────────────────────────────────────────

class TestNoRegistry:
    def test_an_entity_cannot_be_found_by_its_registry_id(self):
        assert _reader()._entity_with_id(("sensor", "huawei", "abc")) is None

    def test_a_device_has_no_model(self):
        assert _reader()._device_model_id("sensor.grid") is None

    def test_a_name_still_says_forecast_but_the_platform_cannot(self):
        reader = _reader()
        assert reader._looks_like_a_forecast("sensor.pv_forecast_today") is True
        assert reader._looks_like_a_forecast("sensor.grid_power") is False

    def test_no_entity_has_no_device_and_no_unit(self):
        reader = _reader()
        assert reader._get_device_for_entity("") is None
        assert reader._get_unit_for_entity("") is None

    def test_a_device_lookup_that_fails_is_logged_and_answers_none(
        self, caplog,
    ):
        reader = _reader()
        with caplog.at_level(logging.DEBUG, logger=LOG):
            assert reader._get_device_for_entity("sensor.grid") is None
            assert reader._get_unit_for_entity("sensor.grid") is None
        assert "Device lookup failed for sensor.grid" in caplog.text
        assert "Unit lookup failed for sensor.grid" in caplog.text

    def test_a_split_meter_name_needs_a_registry(self):
        class _Broken:
            def async_get(self, entity_id):
                raise RuntimeError("registry not loaded")

        assert SensorReader._platform_split_grid_name(
            "sensor.import_power", None) == (False, False)
        assert SensorReader._platform_split_grid_name(
            "sensor.import_power", _Broken()) == (False, False)

    def test_a_config_entrys_members_cannot_be_listed(self):
        reader = _reader()
        assert reader._entry_entity_ids("entry-1", object()) == []
        assert reader._unregistered_entry_entity_ids("entry-1") == []

    def test_nothing_vouches_for_an_integration(self):
        assert _reader()._integration_is_reporting("sensor.grid") is False

    def test_level_and_size_detection_need_an_entity(self):
        reader = _reader()
        assert reader._auto_detect_battery_soc("") is None
        assert reader._auto_detect_battery_soc("no_dot") is None
        assert reader._auto_detect_unit_capacity("") is None
        assert reader._auto_detect_unit_capacity("no_dot") is None


# ── did it report lately? ─────────────────────────────────────────────────

def _now():
    from homeassistant.util import dt as dt_util
    return dt_util.utcnow()


class TestReportedRecently:
    def test_one_entity(self):
        now = _now()
        reader = _reader({
            "sensor.raises": RuntimeError("gone"),
            "sensor.no_stamp": _state(5, last_reported=None,
                                      last_updated=None),
            "sensor.naive": _state(5, last_reported=datetime(2026, 12, 31)),
            "sensor.old": _state(5, last_reported=now - timedelta(hours=1)),
            "sensor.only_updated": _state(
                5, last_reported=None,
                last_updated=now - timedelta(seconds=30)),
        })
        assert reader._entity_reported_recently("sensor.raises") is False
        assert reader._entity_reported_recently("sensor.missing") is False
        assert reader._entity_reported_recently("sensor.no_stamp") is False
        assert reader._entity_reported_recently("sensor.naive") is False
        assert reader._entity_reported_recently("sensor.old") is False
        assert reader._entity_reported_recently("sensor.only_updated") is True

    def test_one_fresh_sibling_is_enough_and_bad_ones_are_passed_over(self):
        now = _now()
        states = {
            "sensor.raises": RuntimeError("gone"),
            "sensor.no_stamp": _state(5, last_reported=None,
                                      last_updated=None),
            "sensor.naive": _state(5, last_reported=datetime(2026, 12, 31)),
            "sensor.only_updated": _state(
                5, last_reported=None,
                last_updated=now - timedelta(seconds=30)),
        }
        reader = _reader(states)
        dull = ["sensor.raises", "sensor.missing", "sensor.no_stamp",
                "sensor.naive"]

        assert reader._any_reported_recently(dull, "sensor.self", now) is False
        assert reader._any_reported_recently(
            dull + ["sensor.only_updated"], "sensor.self", now) is True
        # the entity itself never vouches for itself
        assert reader._any_reported_recently(
            ["sensor.only_updated"], "sensor.only_updated", now) is False


# ── where a helper reads from ─────────────────────────────────────────────

class TestSourceEntities:
    def test_sources_are_found_in_nested_lists_and_sets(self):
        reader = _reader({"sensor.plug_a": _state(1),
                          "sensor.plug_b": _state(2),
                          "sensor.plug_c": _state(3),
                          "sensor.bad": RuntimeError("gone")})
        found = set()

        reader._collect_entity_ids(
            {"sources": ["sensor.plug_a", ("sensor.plug_b",),
                         {"sensor.plug_c"}, "sensor.bad", "sensor.unknown"],
             "kind": "sum"}, found)

        assert found == {"sensor.plug_a", "sensor.plug_b", "sensor.plug_c"}

    def test_the_walk_stops_at_its_depth_cap(self):
        reader = _reader({"sensor.plug_a": _state(1)})
        deep = "sensor.plug_a"
        for _ in range(8):
            deep = [deep]
        found = set()
        reader._collect_entity_ids(deep, found)
        assert found == set()

    def test_unreadable_config_entries_and_states_give_no_source(self):
        reader = _reader({"sensor.helper": RuntimeError("gone")},
                         entries_error=RuntimeError("not loaded"))
        assert reader._resolve_source_entities(
            "sensor.helper", "filter", "entry-1") == []

    def test_a_yaml_helper_names_its_source_in_its_attributes(self):
        reader = _reader({
            "sensor.helper": _state(5, source="sensor.meter"),
            "sensor.meter": _state(5)})
        assert reader._resolve_source_entities(
            "sensor.helper", "filter", None) == ["sensor.meter"]


# ── the night rules of the solar read ─────────────────────────────────────

class TestNightRules:
    def test_a_sun_that_cannot_be_read_is_never_night(self):
        assert _reader({"sun.sun": RuntimeError("gone")})._sun_down() is False
        assert _reader({"sun.sun": _state("below_horizon")})._sun_down() is True

    def test_no_entity_is_not_asleep(self):
        reader = _reader({"sun.sun": _state("below_horizon")})
        assert reader._no_number_asleep("", "solar") is False
        assert reader._no_number_asleep(None, "solar") is False

    def test_a_read_that_raises_is_not_asleep(self):
        reader = _reader({"sensor.pv": RuntimeError("gone"),
                          "sun.sun": _state("below_horizon")})
        assert reader._no_number_asleep("sensor.pv", "solar") is False

    def test_no_reading_at_all_is_not_an_inverter_asleep(self):
        reader = _reader({"sun.sun": _state("below_horizon")})
        assert reader._asleep_at_night((), 5.0) is False
        assert reader._asleep_at_night(("sensor.pv",), None) is False

    def test_a_state_that_raises_is_not_an_inverter_asleep(self):
        reader = _reader({"sensor.pv": RuntimeError("gone"),
                          "sun.sun": _state("below_horizon")})
        assert reader._asleep_at_night(("sensor.pv",), 5.0) is False


# ── small reads ───────────────────────────────────────────────────────────

class TestSmallReads:
    def test_no_entity_reads_zero_or_none(self):
        reader = _reader()
        assert reader._read_sensor("", "grid") == 0.0
        assert reader._read_sensor(None, "battery_soc", allow_none=True) \
            is None

    def test_sensors_of_an_input_that_is_not_held_per_unit_are_summed(self):
        reader = _reader({
            "sensor.a": _state(120, unit_of_measurement="W"),
            "sensor.b": _state(0.3, unit_of_measurement="kW")})
        assert reader._read_sensors_sum(
            ["sensor.a", "sensor.b"], "pool_pump") == pytest.approx(420.0)

    def test_a_side_without_a_pick_never_disputes_the_counter(self):
        assert SensorReader._sides_agree(0.0, 5.0, None) is True
        # the control: a picked side that counted far more disagrees
        assert SensorReader._sides_agree(0.0, 5.0, "sensor.import") is False

    def test_a_found_temperature_sensor_is_kept(self):
        reader = _reader()
        reader._battery_temp_entity = "sensor.pack_temperature"
        reader._inverter_temp_entity = "sensor.inverter_temperature"
        assert reader._autodetect_battery_temperature() \
            == "sensor.pack_temperature"
        assert reader._autodetect_inverter_temperature() \
            == "sensor.inverter_temperature"

    def test_without_a_saved_flip_a_tap_finds_it_off(self):
        assert _reader().user_flip_on_for_tap() is False

    def test_the_manual_grid_check_keeps_its_baselines(self):
        reader = _reader()
        reader._manual_grid_import_baseline = 1234.5
        reader._manual_grid_export_baseline = 987.0
        assert reader._manual_grid_import_baseline == 1234.5
        assert reader._manual_grid_export_baseline == 987.0
        assert reader._manual_grid_audit.baseline_a == 1234.5
        assert reader._manual_grid_audit.baseline_b == 987.0
        assert reader._manual_grid_mismatch_warned is False


class TestCountersAndSizes:
    def test_a_counter_without_a_number_makes_the_sum_unknown(self):
        reader = _reader({
            "sensor.t1": _state(1200.0, unit_of_measurement="kWh"),
            "sensor.t2": _state("offline", unit_of_measurement="kWh"),
            "sensor.t3": _state(500.0, unit_of_measurement="Wh")})
        assert reader._sum_counter_states(["sensor.t1", "sensor.t2"]) is None
        # the control: kWh and Wh add up in kWh
        assert reader._sum_counter_states(
            ["sensor.t1", "sensor.t3"]) == pytest.approx(1200.5)

    def test_a_freshness_check_that_raises_never_costs_the_read(
        self, monkeypatch,
    ):
        reader = _reader({"sensor.pool": _state(750, unit_of_measurement="W")})

        def _boom(*args):
            raise RuntimeError("audit broke")
        monkeypatch.setattr(reader, "_audit_sensor_freshness", _boom)

        assert reader._read_sensor("sensor.pool", "pool_pump") == 750.0

    def test_a_battery_read_from_two_sensors_has_a_known_sign(self):
        reader = _reader()
        reader._battery_read_is_pair = True
        assert reader.battery_sign_from() == "known"
        assert reader.SIGN_FROM_WORDS["known"] \
            == "fixed by the meter or by two sensors"


class TestUnitsOfATotal:
    """Two sensors of one input: each is noted and held on its own."""

    def test_a_unit_is_noted_with_the_sign_the_sum_takes_it_in(self):
        reader = SensorReader.__new__(SensorReader)   # as a bare stand-in
        # the import side of a split meter counts against the total
        assert reader._unit("grid", "sensor.import", 800.0, coef=-1.0) == 800.0
        assert reader._unit("grid", "sensor.export", None) == 0.0
        assert reader._unit_terms == {"grid": [
            ("sensor.import", -800.0, -800.0), ("sensor.export", None, 0.0)]}

    def test_a_dark_unit_keeps_its_last_read_for_the_grace_only(self):
        reader = SensorReader.__new__(SensorReader)
        assert reader._held_unit_w("sensor.pv_east", 1500.0, 100.0) == 1500.0
        assert reader._held_unit_w("sensor.pv_east", None, 110.0) == 1500.0
        late = 100.0 + sr.SENSOR_DARK_READ_GRACE_S + 1
        assert reader._held_unit_w("sensor.pv_east", None, late) is None
        assert reader._held_unit_w("sensor.pv_west", None, 110.0) is None


# ── sign diagnostics ──────────────────────────────────────────────────────

class TestSignDiagnostics:
    def test_a_question_that_raises_reads_as_unknown(self):
        def _boom(*args):
            raise RuntimeError("no evidence yet")
        assert _reader()._sign_from_for_diag(_boom, "b1") == {
            "sign_from": None, "sign_from_words": None}

    def test_an_owner_lookup_that_raises_gives_no_brand(
        self, monkeypatch, caplog,
    ):
        reader = _reader()

        def _boom(entity_id):
            raise RuntimeError("registry gone")
        monkeypatch.setattr(reader, "_entity_owner", _boom)

        with caplog.at_level(logging.DEBUG, logger=LOG):
            assert reader._grid_brand_seed("sensor.grid") == (None, None)
            assert reader._battery_brand("b1", "sensor.pack_power") is None
            assert reader._owner_platform("sensor.grid") is None
        assert "Grid-sign brand lookup failed for sensor.grid" in caplog.text
        assert "Battery-sign brand lookup failed for b1" in caplog.text

    def test_the_whole_payload_survives_failing_lookups(self, monkeypatch):
        reader = _reader({"sensor.grid": _state(-450, unit_of_measurement="W")},
                         {"grid_power_sensor": "sensor.grid"})
        reader._grid_source_key = "combined:sensor.grid"

        def _boom(*args, **kwargs):
            raise RuntimeError("lookup failed")
        monkeypatch.setattr(reader, "_grid_seed_entity", _boom)
        monkeypatch.setattr(reader, "grid_sign_fixed", _boom)
        monkeypatch.setattr(reader, "_device_model_id", _boom)

        payload = reader.grid_sign_diagnostics()

        # what was read is still shown: 450 W of import, as the meter gave it
        assert payload["grid_power_sensor"] == "sensor.grid"
        assert payload["grid_power_raw_state"] == "-450"
        assert payload["grid_source_kind"] == "combined"
        # what could not be asked is unknown, not a guess
        assert payload["grid_seed_sensor"] is None
        assert payload["grid_platform"] is None
        assert payload["brand_seeded"] is False
        assert payload["grid_sign_fixed"] is None
        assert payload["grid_read_model_id"] is None

    def test_a_brand_lookup_that_raises_leaves_the_platform_unknown(
        self, monkeypatch,
    ):
        reader = _reader({"sensor.grid": _state(-450, unit_of_measurement="W")},
                         {"grid_power_sensor": "sensor.grid"})
        monkeypatch.setattr(reader, "_grid_seed_entity",
                            lambda: "sensor.grid")

        def _boom(entity_id):
            raise RuntimeError("lookup failed")
        monkeypatch.setattr(reader, "_grid_brand_seed", _boom)

        payload = reader.grid_sign_diagnostics()

        assert payload["grid_seed_sensor"] == "sensor.grid"
        assert payload["grid_platform"] is None
        assert payload["brand_seeded"] is False
