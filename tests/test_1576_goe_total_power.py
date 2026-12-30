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

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from custom_components.solar_energy_management import charger_refs as refs
from custom_components.solar_energy_management.coordinator.coordinator import (
    SEMCoordinator,
)
from custom_components.solar_energy_management.hardware_detection import (
    _OTHER_CIRCUIT_SEGMENTS,
    _reject_capability_sensor,
    build_detection_report,
    discover_all_ev_chargers_from_registry,
)
from custom_components.solar_energy_management.sensor import ev_power_upstreams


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
        "goecharger_", "", 1), eid.split("garage_", 1)[1], "power", unit)
        for eid, unit in rows]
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


class TestNoTotal:
    """A box without ``nrg`` 11 (its owner turned "Current power" off: it is
    a diagnostic entity on syssi) reads ``tpa``, the 30 s mean of the total,
    in either order — not a phase or the switch level by registry order."""

    def test_syssi_reads_the_mean(self):
        rows = [r for r in _SYSSI if r[1] != "222819-sensor-nrg-11"]
        assert _power(_syssi(rows)) == _S + "tpa"
        assert _power(list(reversed(_syssi(rows)))) == _S + "tpa"

    def test_syssi_before_translation_keys_reads_the_mean(self):
        """syssi's unique id ends ``-tpa-0``."""
        rows = [_entry(e.entity_id, e.platform, e.unique_id, None,
                       e.original_device_class, e.unit_of_measurement)
                for e in _syssi() if e.unique_id != "222819-sensor-nrg-11"]
        assert _power(rows) == _S + "tpa"

    def test_marq24_reads_the_mean(self):
        rows = [e for e in _marq() if e.translation_key != "nrg_11"]
        assert _power(rows) == "sensor.goe_333972_tpa"
        assert _power(list(reversed(rows))) == "sensor.goe_333972_tpa"

    def test_either_source_names_the_total(self):
        """A build whose translation key has no index still says it in
        its unique id."""
        rows = [_entry(e.entity_id, e.platform, e.unique_id,
                       "nrg" if e.unique_id.startswith("222819-sensor-nrg-")
                       else e.translation_key,
                       e.original_device_class, e.unit_of_measurement)
                for e in _syssi()]
        assert _power(rows) == SYSSI_TOTAL


class TestTheGuardKnowsTheIdsKeys:
    """go-e's ids powers are another circuit for every path the guard
    covers, not only the go-e rule."""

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


def _device_of(eid):
    return "dev-goe" if "go_echarger_222819" in str(eid) else None


class TestASavedBoxHeals:
    """The reporter's charger was saved with ``pakku``. The refs keep what
    detection found apart from what the user set, and take detection's new
    answer at the next start."""

    def _two_starts(self, edit, **more):
        """Start 1 before the fix, a writer's edit, start 2 after it."""
        old = {k: v for k, v in self._card(SYSSI_PAKKU).items() if k != "id"}
        new = {**old, "ev_charging_power_sensor": SYSSI_TOTAL, **more}
        ref1, out1 = refs.reconcile(
            data_list=None, legacy=[self._card(SYSSI_PAKKU)], refs=None,
            sig=None, device_of=_device_of, live_by_device={"dev-goe": old})
        assert out1[0]["ev_charging_power_sensor"] == SYSSI_PAKKU
        legacy = [edit(dict(out1[0]))]
        _ref2, out2 = refs.reconcile(
            data_list=None, legacy=legacy, refs=ref1,
            sig=refs.signature(out1), device_of=_device_of,
            live_by_device={"dev-goe": new})
        return out2[0]

    def test_no_edit(self):
        assert self._two_starts(lambda c: c)["ev_charging_power_sensor"] == \
            SYSSI_TOTAL

    def test_a_slider_moved_before_the_update(self):
        """A per-charger setting rewrites the stored list with the old
        power sensor in it. That copy is not the user's pick."""
        card = self._two_starts(lambda c: {**c, "ev_target_soc": 80})
        assert card["ev_charging_power_sensor"] == SYSSI_TOTAL
        assert card["ev_target_soc"] == 80

    def test_a_role_detection_adds_is_not_taken_as_cleared(self):
        card = self._two_starts(lambda c: {**c, "ev_target_soc": 80},
                                ev_total_energy_sensor=_S + "eto")
        assert card["ev_total_energy_sensor"] == _S + "eto"

    def test_a_sensor_picked_by_hand_before_the_update_stays(self):
        card = self._two_starts(
            lambda c: {**c, "ev_charging_power_sensor": _S + "tpa"})
        assert card["ev_charging_power_sensor"] == _S + "tpa"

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


class TestEveryReaderFollowsTheCard:
    """The setup wizard writes the power sensor at the top level beside the
    card, and never again. Once the card is fixed, the readers that took
    the top-level key first must not keep the old sensor."""

    _CONFIG = {"ev_charging_power_sensor": SYSSI_PAKKU,
               "ev_chargers": [{"id": "goe",
                                "ev_charging_power_sensor": SYSSI_TOTAL}]}

    def test_the_push_between_cycles(self):
        assert ev_power_upstreams(self._CONFIG) == [SYSSI_TOTAL]

    def test_the_push_on_an_old_flat_install(self):
        assert ev_power_upstreams(
            {"ev_charging_power_sensor": SYSSI_PAKKU}) == [SYSSI_PAKKU]
        assert ev_power_upstreams({"ev_power_sensor": "sensor.a"}) == \
            ["sensor.a"]
        assert ev_power_upstreams({}) == []

    def test_the_push_with_two_chargers(self):
        cfg = {"ev_chargers": [{"ev_charging_power_sensor": "sensor.a"},
                               {"id": "b"},
                               {"ev_charging_power_sensor": "sensor.b"}]}
        assert ev_power_upstreams(cfg) == ["sensor.a", "sensor.b"]
        same = {"ev_chargers": [{"ev_charging_power_sensor": "sensor.a"},
                                {"ev_charging_power_sensor": "sensor.a"}]}
        assert ev_power_upstreams(same) == ["sensor.a", "sensor.a"]

    def test_the_history_seed(self):
        detector = MagicMock(_soc_anchored=False, _last_full_timestamp=None)
        detector.async_seed_from_history = AsyncMock(return_value=None)
        fake = SimpleNamespace(
            _storage=MagicMock(), config=self._CONFIG, hass=MagicMock(),
            _sensor_reader=SimpleNamespace(
                config=SimpleNamespace(ev_power_sensor=SYSSI_PAKKU)),
            _energy_dashboard_config=None, _ev_taper_detector=detector)
        asyncio.run(SEMCoordinator._seed_ev_intelligence_from_history(fake))
        assert detector.async_seed_from_history.await_args.args[1] == \
            SYSSI_TOTAL

    def test_the_history_seed_never_takes_the_second_charger(self):
        """The detector it teaches is the first charger's."""
        detector = MagicMock(_soc_anchored=False, _last_full_timestamp=None)
        detector.async_seed_from_history = AsyncMock(return_value=None)
        cfg = {"ev_charging_power_sensor": SYSSI_TOTAL,
               "ev_chargers": [{"id": "a"},
                               {"id": "b", "ev_charging_power_sensor": "sensor.b"}]}
        fake = SimpleNamespace(
            _storage=MagicMock(), config=cfg, hass=MagicMock(),
            _sensor_reader=SimpleNamespace(
                config=SimpleNamespace(ev_power_sensor=SYSSI_TOTAL)),
            _energy_dashboard_config=None, _ev_taper_detector=detector)
        asyncio.run(SEMCoordinator._seed_ev_intelligence_from_history(fake))
        assert detector.async_seed_from_history.await_args.args[1] == \
            SYSSI_TOTAL
