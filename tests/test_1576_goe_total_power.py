"""#1576 — a go-e on MQTT: SEM read the home battery's power as the charge.

Reporter (@luebbe, go-e firmware 60.6, syssi/homeassistant-goecharger-mqtt):
SEM bound ``sensor.go_echarger_xxxx_pakku`` ("Power from battery (from
ids)") as the charger's power. When the automation that feeds the box
stopped, SEM filed "sensor unavailable" for it.

Root cause: ``_discover_goecharger_mqtt`` kept the LAST ``device_class:
power`` sensor of the box. A go-e publishes a dozen: three phases and the
neutral (``nrg`` 7-10), the total (``nrg`` 11), a 30 s mean (``tpa``), a
switch level (``spl3``), and the grid, solar and battery powers an
automation SENDS the box (``pgrid``, ``ppv``, ``pakku``). In syssi's order
``pakku`` is last. The guard that swaps another circuit for the charge (bug
class 89, #1034) reads the entity's own words, and ``pakku`` is one word it
did not know. marq24's go-e integration shares the rule and read ``tpa``;
cathiele's older one read ``power_average`` the same way.

The fix asks for the total by its go-e key (``nrg`` 11; cathiele: ``p_all``)
and teaches the guard go-e's ``ids`` keys. The registries below are built
from each integration's source, in their creation order.
"""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from custom_components.solar_energy_management import charger_refs as refs
from custom_components.solar_energy_management.hardware_detection import (
    _OTHER_CIRCUIT_SEGMENTS,
    _reject_capability_sensor,
    build_detection_report,
    discover_all_ev_chargers_from_registry,
)


def _entry(entity_id, platform, unique_id, translation_key, device_class,
           unit):
    return SimpleNamespace(
        entity_id=entity_id, platform=platform, device_id="dev-goe",
        original_device_class=device_class, disabled_by=None,
        original_unit_of_measurement=unit, unit_of_measurement=unit,
        translation_key=translation_key, unique_id=unique_id,
        config_entry_id="entry-goe", has_entity_name=True,
        original_name=None, entity_category=None,
    )


def _registry(entries):
    registry = MagicMock()
    registry.entities.values.return_value = entries
    return registry


def _discover(entries):
    with patch(
        "custom_components.solar_energy_management.hardware_detection."
        "entity_registry.async_get",
        return_value=_registry(entries),
    ):
        return discover_all_ev_chargers_from_registry(MagicMock())


def _power(entries):
    chargers = _discover(entries)
    assert len(chargers) == 1, chargers
    return chargers[0].get("ev_charging_power_sensor")


# ── syssi/homeassistant-goecharger-mqtt (definitions/*.py, main) ──────
# The entity id is the MQTT topic, so every ``nrg`` value gets the same
# one and Home Assistant numbers them: "Current power" (``nrg`` 11) is
# ``…_nrg_12``, and ``…_nrg_11`` is "Power N". The unique id and the
# translation key carry the real index.
_S = "sensor.go_echarger_222819_"
_SYSSI = [
    (_S + "ate", "222819-sensor-ate-0", "ate", "energy", "Wh"),
    (_S + "spl3", "222819-sensor-spl3-0", "spl3", "power", "W"),
    (_S + "car", "222819-sensor-car-car", "car", "enum", None),
    (_S + "eto", "222819-sensor-eto-0", "eto", "energy", "Wh"),
    (_S + "nrg_8", "222819-sensor-nrg-7", "nrg_7", "power", "W"),
    (_S + "nrg_9", "222819-sensor-nrg-8", "nrg_8", "power", "W"),
    (_S + "nrg_10", "222819-sensor-nrg-9", "nrg_9", "power", "W"),
    (_S + "nrg_11", "222819-sensor-nrg-10", "nrg_10", "power", "W"),
    (_S + "nrg_12", "222819-sensor-nrg-11", "nrg_11", "power", "W"),
    (_S + "tpa", "222819-sensor-tpa-0", "tpa", "power", "W"),
    (_S + "wh", "222819-sensor-wh-0", "wh", "energy", "Wh"),
    (_S + "cards", "222819-sensor-cards-0", "cards_0", "energy", "Wh"),
    (_S + "ppv", "222819-sensor-ppv-0", "ppv", "power", "W"),
    (_S + "pgrid", "222819-sensor-pgrid-0", "pgrid", "power", "W"),
    (_S + "pakku", "222819-sensor-pakku-0", "pakku", "power", "W"),
    ("binary_sensor.go_echarger_222819_car", "222819-binary_sensor-car-1",
     "car_1", None, None),
    ("binary_sensor.go_echarger_222819_adi", "222819-binary_sensor-adi-0",
     "adi", None, None),
    ("number.go_echarger_222819_ama", "222819-number-ama-0", "ama",
     "current", "A"),
    ("number.go_echarger_222819_amp", "222819-number-amp-0", "amp",
     "current", "A"),
    ("select.go_echarger_222819_frc", "222819-select-frc-frc", "frc",
     None, None),
    ("select.go_echarger_222819_psm", "222819-select-psm-psm", "psm",
     None, None),
]
SYSSI_TOTAL = _S + "nrg_12"
SYSSI_PAKKU = _S + "pakku"


def _syssi(rows=None, platform="goecharger_mqtt"):
    return [_entry(eid, platform, uid, key, dc, unit)
            for eid, uid, key, dc, unit in (rows or _SYSSI)]


# ── marq24/ha-goecharger-api2 (const.py, main) ───────────────────────
_M = "goe_333972_"
_MARQ = [
    ("binary_sensor." + _M + "car_0", "car_0", "plug", None),
    ("binary_sensor." + _M + "alw", "alw", None, None),
    ("number." + _M + "amp", "amp", "current", "A"),
    ("select." + _M + "frc", "frc", None, None),
    ("sensor." + _M + "nrg_7", "nrg_7", "power", "W"),
    ("sensor." + _M + "nrg_8", "nrg_8", "power", "W"),
    ("sensor." + _M + "nrg_9", "nrg_9", "power", "W"),
    ("sensor." + _M + "nrg_10", "nrg_10", "power", "W"),
    ("sensor." + _M + "nrg_11", "nrg_11", "power", "W"),
    ("sensor." + _M + "car_value", "car_value", None, None),
    ("sensor." + _M + "eto", "eto", "energy", "Wh"),
    ("sensor." + _M + "mmp", "mmp", "power", "W"),
    ("sensor." + _M + "pakku", "pakku", "power", "W"),
    ("sensor." + _M + "pgrid", "pgrid", "power", "W"),
    ("sensor." + _M + "ppv", "ppv", "power", "W"),
    ("sensor." + _M + "pvopt_averagepakku", "pvopt_averagepakku", "power", "W"),
    ("sensor." + _M + "pvopt_averagepgrid", "pvopt_averagepgrid", "power", "W"),
    ("sensor." + _M + "pvopt_averageppv", "pvopt_averageppv", "power", "W"),
    ("sensor." + _M + "tpa", "tpa", "power", "W"),
    ("sensor." + _M + "wh", "wh", "energy", "Wh"),
]


def _marq():
    return [_entry(eid, "goecharger_api2",
                   "goecharger_api2." + eid.split(".", 1)[1], key, dc, unit)
            for eid, key, dc, unit in _MARQ]


# ── cathiele/homeassistant-goecharger (sensor.py, main) ──────────────
# entity id and unique id are ``<charger>_<go-e key>``; ``power_average``
# comes with API v2, the ``pv_data_…`` sensors when an automation sends
# the box PV data.
_C = "sensor.goecharger_garage_"
_CATHIELE = [
    (_C + "p_l1", "kW"), (_C + "p_l2", "kW"), (_C + "p_l3", "kW"),
    (_C + "p_n", "kW"), (_C + "p_all", "kW"), (_C + "power_average", "W"),
    (_C + "pv_data_grid", "W"), (_C + "pv_data_pv", "W"),
    (_C + "pv_data_battery", "W"),
]


def _cathiele(pv_data=True):
    rows = [r for r in _CATHIELE if pv_data or "pv_data" not in r[0]]
    out = [_entry(eid, "goecharger", eid.split(".", 1)[1].replace(
        "goecharger_", "", 1), None, "power", unit) for eid, unit in rows]
    out.append(_entry("number.goecharger_garage_max_current", "goecharger",
                      "garage_max_current", None, "current", "A"))
    return out


class TestTheReportersBox:
    def test_power_is_the_box_total_not_the_battery(self):
        assert _power(_syssi()) == SYSSI_TOTAL

    def test_the_old_rule_really_took_pakku(self):
        """Non-vacuous: the rule that was there — device class alone, the
        last one wins — gives exactly the sensor the reporter saw."""
        powers = [e for e, _u, _k, dc, _un in _SYSSI if dc == "power"]
        assert powers[-1] == SYSSI_PAKKU

    def test_registry_order_does_not_decide(self):
        assert _power(list(reversed(_syssi()))) == SYSSI_TOTAL

    def test_the_entity_id_number_is_not_the_index(self):
        """``…_nrg_11`` is "Power N" on syssi: the key is read from the
        unique id when the translation key is missing, never from the id."""
        rows = [_entry(e.entity_id, e.platform, e.unique_id, None,
                       e.original_device_class, e.unit_of_measurement)
                for e in _syssi()]
        assert _power(rows) == SYSSI_TOTAL

    def test_the_controls_are_unchanged(self):
        charger = _discover(_syssi())[0]
        assert charger["ev_current_control_entity"] == \
            "number.go_echarger_222819_amp"
        assert charger["ev_charge_mode_entity"] == \
            "select.go_echarger_222819_frc"

    def test_the_report_the_refs_read_says_the_same(self):
        """The charger refs heal a saved box from this report each start."""
        report = build_detection_report(MagicMock(), registry=_registry(_syssi()))
        goe = [c for c in report["chargers"]
               if c.get("platform") == "goecharger_mqtt"]
        assert goe
        assert goe[0]["mapped"]["ev_charging_power_sensor"]["entity"] == \
            SYSSI_TOTAL


class TestNoTotalStillNeverTheBattery:
    """A box without ``nrg`` 11 (disabled by its owner) keeps the old rule,
    and the guard still swaps go-e's ids powers for a reading of the box."""

    def test_pakku_is_swapped(self):
        rows = [r for r in _SYSSI if r[1] != "222819-sensor-nrg-11"]
        power = _power(_syssi(rows))
        assert power not in {_S + "pakku", _S + "pgrid", _S + "ppv"}

    def test_each_ids_key_is_another_circuit(self):
        assert {"pakku", "pgrid", "ppv", "pvopt"} <= _OTHER_CIRCUIT_SEGMENTS

    def test_the_guard_swaps_on_any_brand(self):
        ents = [
            _entry("sensor.box_pakku", "x", "u1", "pakku", "power", "W"),
            _entry("sensor.box_pgrid", "x", "u2", "pgrid", "power", "W"),
            _entry("sensor.box_ppv", "x", "u3", "ppv", "power", "W"),
            _entry("sensor.box_pvopt_averagepakku", "x", "u4",
                   "pvopt_averagepakku", "power", "W"),
            _entry("sensor.box_charging_power", "x", "u5", None, "power", "W"),
        ]
        for bound in ("sensor.box_pakku", "sensor.box_pgrid",
                      "sensor.box_ppv", "sensor.box_pvopt_averagepakku"):
            result = {"ev_charging_power_sensor": bound}
            _reject_capability_sensor(result, ents)
            assert result["ev_charging_power_sensor"] == \
                "sensor.box_charging_power", bound


class TestMarq24:
    def test_power_is_nrg_11(self):
        assert _power(_marq()) == "sensor.goe_333972_nrg_11"

    def test_either_order(self):
        assert _power(list(reversed(_marq()))) == "sensor.goe_333972_nrg_11"

    def test_the_old_rule_took_the_30s_mean(self):
        powers = [e for e, _k, dc, _u in _MARQ if dc == "power"]
        assert powers[-1] == "sensor.goe_333972_tpa"


class TestCathiele:
    def test_power_is_p_all_with_pv_data(self):
        assert _power(_cathiele()) == _C + "p_all"

    def test_power_is_p_all_without_pv_data(self):
        """The old rule kept ``power_average`` here: a 30 s mean."""
        rows = [e for e, _u in _CATHIELE if "pv_data" not in e]
        assert rows[-1] == _C + "power_average"
        assert _power(_cathiele(pv_data=False)) == _C + "p_all"

    def test_either_order(self):
        assert _power(list(reversed(_cathiele(pv_data=False)))) == _C + "p_all"


class TestASavedBoxHeals:
    """The reporter's charger was saved with ``pakku``. The refs keep what
    detection found apart from what the user set, and take detection's new
    answer at the next start."""

    def _card(self, power):
        return {"id": "goe", "ev_charging_power_sensor": power,
                "ev_current_control_entity": "number.go_echarger_222819_amp",
                "ev_charge_mode_entity": "select.go_echarger_222819_frc",
                "ev_charging_sensor": "binary_sensor.go_echarger_222819_car"}

    def test_detections_old_pick_follows_the_new_answer(self):
        before = {k: v for k, v in self._card(SYSSI_PAKKU).items() if k != "id"}
        ref = refs.card_to_ref(self._card(SYSSI_PAKKU), "dev-goe", before)
        now = {**before, "ev_charging_power_sensor": SYSSI_TOTAL}
        ref = refs.refresh_found([ref], {"dev-goe": now})[0]
        assert refs.resolve(ref, now)["ev_charging_power_sensor"] == SYSSI_TOTAL

    def test_a_pick_by_hand_stays(self):
        live = {k: v for k, v in self._card(_S + "tpa").items() if k != "id"}
        ref = refs.card_to_ref(self._card(SYSSI_PAKKU), "dev-goe", live)
        now = {**live, "ev_charging_power_sensor": SYSSI_TOTAL}
        ref = refs.refresh_found([ref], {"dev-goe": now})[0]
        assert refs.resolve(ref, now)["ev_charging_power_sensor"] == SYSSI_PAKKU
