"""#1577 — a go-e: SEM read "Car connected" as "a car charges".

Both go-e integrations publish "Car connected", a binary sensor built from
go-e's ``car`` key (the car state). It is on for every state above Idle:
charging, waiting for the car, complete, error. So it says a car is
plugged in, never that it charges.

``_discover_goecharger_mqtt`` (syssi's and marq24's integrations) took any
binary sensor with "car" in its name as the charging sensor. On syssi's it
was the only state sensor bound (it sets no device class, so no plug was
found). On marq24's it was the plug (``device_class: plug``) AND the
charge. A car that was full or waiting read as charging, and the charger's
status said "charging" at 0 W.

The fix: a plug never says a car charges (``says_a_plug``: HA's class
``plug``, or go-e's ``car`` key on a binary sensor). The go-e rule binds
"Car connected" as the plug and syssi's "Car state" (an ``enum``) as the
charge; every brand's name rule skips a plug for the charge; the choke
point drops one any path still binds; a saved charger loses it at the next
start, whoever saved it. The registries are the ones #1576 built from each
integration's source.
"""
from __future__ import annotations

import json
import logging
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from custom_components.solar_energy_management import charger_refs as cr
from custom_components.solar_energy_management import hardware_detection as hd
from custom_components.solar_energy_management.coordinator.charger_adapters import (
    status_enum as se,
)
from custom_components.solar_energy_management.coordinator.charger_adapters.generic import (
    GenericAdapter,
)
from custom_components.solar_energy_management.coordinator.charger_types import (
    ChargerPower,
)
from custom_components.solar_energy_management.coordinator.sensor_reader import (
    SensorReader,
)

from .test_1576_goe_total_power import (
    _MARQ,
    _SYSSI,
    SYSSI_TOTAL,
    _discover,
    _entry,
    _marq,
    _registry,
    _syssi,
)

S_PLUG = "binary_sensor.go_echarger_222819_car"     # "Car connected"
S_STATE = "sensor.go_echarger_222819_car"           # "Car state" (enum)
M_PLUG = "binary_sensor.goe_333972_car_0"           # "Car connected" (plug)
#: syssi's "Car state" options (``_CODE_STATES["car"]``)
SYSSI_STATES = ["unknown_error", "idle", "charging", "wait_for_car",
                "complete", "error"]


def _one(entries):
    chargers = _discover(entries)
    assert len(chargers) == 1, chargers
    return chargers[0]


# ── detection ───────────────────────────────────────────────────────────

class TestSyssi:
    def test_the_plug_is_car_connected_and_the_charge_is_car_state(self):
        charger = _one(_syssi())
        assert charger["ev_connected_sensor"] == S_PLUG
        assert charger["ev_charging_sensor"] == S_STATE

    def test_registry_order_does_not_decide(self):
        charger = _one(list(reversed(_syssi())))
        assert charger["ev_connected_sensor"] == S_PLUG
        assert charger["ev_charging_sensor"] == S_STATE

    def test_the_old_rule_took_car_connected(self):
        """Non-vacuous: "car" is in the sensor's own name, it has no device
        class, and it is a plug by its go-e key."""
        entries = _syssi()
        plug = next(e for e in entries if e.entity_id == S_PLUG)
        assert "car" in hd._own_names(entries)[S_PLUG]
        assert plug.original_device_class is None
        assert hd.says_a_plug(plug)

    def test_before_translation_keys_the_unique_id_says_it(self):
        rows = [_entry(e.entity_id, e.platform, e.unique_id, None,
                       e.original_device_class, e.unit_of_measurement)
                for e in _syssi()]
        charger = _one(rows)
        assert charger["ev_connected_sensor"] == S_PLUG
        assert charger["ev_charging_sensor"] == S_STATE

    def test_car_state_turned_off_leaves_the_power_to_say_it(self):
        rows = [r for r in _SYSSI if r[0] != S_STATE]
        charger = _one(_syssi(rows))
        assert charger["ev_connected_sensor"] == S_PLUG
        assert "ev_charging_sensor" not in charger

    def test_the_rest_is_unchanged(self):
        charger = _one(_syssi())
        assert charger["ev_charging_power_sensor"] == SYSSI_TOTAL
        assert charger["ev_current_control_entity"] == \
            "number.go_echarger_222819_amp"
        assert charger["ev_charge_mode_entity"] == \
            "select.go_echarger_222819_frc"

    def test_the_report_the_refs_read_says_the_same(self):
        report = hd.build_detection_report(MagicMock(),
                                           registry=_registry(_syssi()))
        (goe,) = [c for c in report["chargers"]
                  if c.get("platform") == "goecharger_mqtt"]
        assert goe["mapped"]["ev_connected_sensor"]["entity"] == S_PLUG
        assert goe["mapped"]["ev_charging_sensor"]["entity"] == S_STATE


class TestMarq24:
    def test_the_plug_stays_and_nothing_is_the_charge(self):
        """marq24's "Car state" is a word in the install's language, and
        its raw code sensor a number: the power says the charge."""
        charger = _one(_marq())
        assert charger["ev_connected_sensor"] == M_PLUG
        assert "ev_charging_sensor" not in charger

    def test_the_raw_code_sensor_is_not_the_charge(self):
        """"Car state [CODE]" (off by default) holds 1 for Idle; a number
        above 0 reads as "on"."""
        rows = [*_MARQ, ("sensor.goe_333972_car", "car", None, None)]
        entries = [_entry(eid, "goecharger_api2",
                          "goecharger_api2." + eid.split(".", 1)[1], key, dc,
                          unit) for eid, key, dc, unit in rows]
        charger = _one(entries)
        assert "ev_charging_sensor" not in charger
        assert charger["ev_connected_sensor"] == M_PLUG

    def test_the_old_rule_took_the_plug_for_the_charge(self):
        entries = _marq()
        assert "car" in hd._own_names(entries)[M_PLUG]
        assert hd.says_a_plug(next(e for e in entries if e.entity_id == M_PLUG))


class TestSaysAPlug:
    def test_the_go_e_key_is_read_only_on_a_go_e(self):
        """Another integration's ``car_1`` binary with no class says
        nothing about a plug."""
        other = _entry("binary_sensor.van_car", "some_car", "x-car-1",
                       "car_1", None, None)
        goe = _entry("binary_sensor.van_car", "goecharger_mqtt", "x-car-1",
                     "car_1", None, None)
        assert not hd.says_a_plug(other)
        assert hd.says_a_plug(goe)

    def test_the_class_says_it_on_any_brand(self):
        assert hd.says_a_plug(_entry("binary_sensor.box_car", "any", "u",
                                     None, "plug", None))
        assert not hd.says_a_plug(_entry("sensor.box_car", "any", "u",
                                         None, "plug", None))

    def test_other_go_e_binaries_are_not_a_plug(self):
        for e in _syssi() + _marq():
            if e.entity_id.startswith("binary_sensor.") and \
                    e.entity_id not in (S_PLUG, M_PLUG):
                assert not hd.says_a_plug(e), e.entity_id


# ── what SEM reads from it ──────────────────────────────────────────────

def _reader(states):
    hass = MagicMock()
    hass.states.get = lambda eid: (SimpleNamespace(state=states[eid],
                                                   attributes={})
                                   if eid in states else None)
    reader = SensorReader.__new__(SensorReader)
    reader.hass = hass
    return reader


class TestTheReading:
    @pytest.mark.parametrize("state,charging", [
        ("charging", True), ("idle", False), ("wait_for_car", False),
        ("complete", False), ("error", False), ("unknown_error", False)])
    def test_car_state_says_the_charge(self, state, charging):
        reader = _reader({S_STATE: state})
        assert SensorReader._read_binary_sensor(
            reader, S_STATE, "ev_charging") is charging

    def test_the_old_binding_read_a_full_car_as_charging(self):
        """"Car connected" is on while the car is full ("complete")."""
        reader = _reader({S_PLUG: "on"})
        assert SensorReader._read_binary_sensor(
            reader, S_PLUG, "ev_charging") is True

    def test_car_connected_is_the_plug(self):
        reader = _reader({S_PLUG: "on"})
        assert SensorReader._read_binary_sensor(reader, S_PLUG, "ev_plug")
        reader = _reader({S_PLUG: "off"})
        assert not SensorReader._read_binary_sensor(reader, S_PLUG, "ev_plug")


def _adapter(status_entity, state):
    dev = MagicMock()
    dev.hass = MagicMock()
    dev.hass.states.get = lambda eid: (
        SimpleNamespace(state=state, attributes={})
        if eid == status_entity else None)
    dev.charging_status_entity = status_entity
    dev.start_stop_entity = None
    dev.stop_select = lambda: None
    return GenericAdapter(dev)


def _p(power_w):
    return ChargerPower(charger_id="goe", power_w=power_w, connected=True,
                        charging=False)


class TestTheAdapter:
    """The charger's adapter takes its status sensor over the power."""

    def test_a_full_car_drew_nothing_but_read_as_charging(self):
        assert _adapter(S_PLUG, "on").actual_charging(_p(0.0)) is True

    @pytest.mark.parametrize("state", ["complete", "wait_for_car"])
    def test_car_state_says_no_charge(self, state):
        adapter = _adapter(S_STATE, state)
        assert adapter.status_answer() is False
        assert adapter.actual_charging(_p(0.0)) is False

    def test_car_state_says_the_charge(self):
        assert _adapter(S_STATE, "charging").actual_charging(_p(0.0)) is True

    def test_idle_leaves_it_to_the_power(self):
        adapter = _adapter(S_STATE, "idle")
        assert adapter.status_answer() is None
        assert adapter.actual_charging(_p(0.0)) is False
        assert adapter.actual_charging(_p(7000.0)) is True


def _detector(registry):
    detector = hd.EVChargerDetector.__new__(hd.EVChargerDetector)
    detector.hass = MagicMock()
    detector._entity_registry = MagicMock()
    detector._entity_registry.async_get = registry.get
    return detector


class TestTheWords:
    def test_waiting_and_complete_say_a_car_in_and_no_charge(self):
        for word in ("wait_for_car", "complete"):
            assert se.classify_charger_status(word) == "not_charging"
            assert se.is_cable_present(word) is True

    def test_idle_stays_unknown(self):
        assert se.classify_charger_status("idle") == "unknown"
        assert se.is_cable_present("idle") is None

    def test_the_setup_wizard_takes_car_state_in_any_state(self):
        """syssi's "Car state" lists no options: the wizard reads its states
        from the source's list, so it takes the sensor at rest ("idle")."""
        assert list(se.GOE_CAR_STATES) == SYSSI_STATES
        assert se.knows_status("unknown_error")
        assert not se.knows_status("idle")
        entry = next(e for e in _syssi() if e.entity_id == S_STATE)
        detector = _detector({S_STATE: entry})
        for state in SYSSI_STATES:
            detector.hass.states.get = lambda eid, s=state: SimpleNamespace(
                state=s, attributes={})
            assert detector._validate_entity(S_STATE, "ev_charging"), state
        # it is not a plug: "idle" and the errors say nothing about the cable
        detector.hass.states.get = lambda eid: SimpleNamespace(
            state="idle", attributes={})
        assert not detector._validate_entity(S_STATE, "ev_connected")

    def test_another_sensor_at_idle_is_still_refused(self):
        other = _entry("sensor.box_state", "some_box", "u", "car", "enum",
                       None)
        for registry in ({"sensor.box_state": other}, {}):
            detector = _detector(registry)
            detector.hass.states.get = lambda eid: SimpleNamespace(
                state="idle", attributes={})
            assert not detector._validate_entity("sensor.box_state",
                                                 "ev_charging")

    def test_no_word_says_two_things(self):
        for word in ("wait_for_car", "complete", "unknown_error"):
            assert word not in se._CHARGING | se._LOCKED | se._CABLE_ABSENT


# ── the class: every brand, every path ──────────────────────────────────

def _plain(entity_id, platform, device_id, device_class=None, unit=None):
    return SimpleNamespace(
        entity_id=entity_id, platform=platform, device_id=device_id,
        original_device_class=device_class, disabled_by=None,
        original_unit_of_measurement=unit, unit_of_measurement=unit,
        translation_key=None, unique_id=entity_id.split(".", 1)[1],
        config_entry_id="entry-1")


_ROWS = [
    ("sensor", "charging_power", "power", "W"),
    ("sensor", "total_energy", "energy", "kWh"),
    ("number", "charging_current", "current", "A"),
    ("switch", "charge", None, None),
]
#: a plug sensor whose own name holds both "car" and "charg" — every
#: brand's charging word
PLUG = "binary_sensor.garage_box_car_charger_plug"


def _every_platform(plug_class, plug_first):
    entries = []
    for platform, _fn in hd._EV_CHARGER_PLATFORMS:
        dev = f"{platform}-box"
        rows = [_plain(f"{dom}.garage_box_{own}", platform, dev, dc, unit)
                for dom, own, dc, unit in _ROWS]
        plug = _plain(PLUG, platform, dev, plug_class)
        entries += [plug, *rows] if plug_first else [*rows, plug]
    return entries


def _all(entries):
    registry = MagicMock()
    registry.entities.values.return_value = entries
    with patch.object(hd.entity_registry, "async_get", return_value=registry):
        return hd.discover_all_ev_chargers_from_registry(MagicMock())


def _bound_as_charging(found):
    return {c.get("_platform") for c in found
            if c.get("ev_charging_sensor") == PLUG}


@pytest.mark.parametrize("plug_first", [True, False])
def test_the_name_rules_do_bite(plug_first):
    """Non-vacuous: with no device class, several brands' name rules bind
    the same sensor as the charge."""
    bitten = _bound_as_charging(_all(_every_platform(None, plug_first)))
    assert {"zaptec", "goecharger", "wallbox"} <= bitten
    assert len(bitten) >= 5


@pytest.mark.parametrize("plug_first", [True, False])
def test_no_brand_reads_a_plug_as_the_charge(plug_first):
    found = _all(_every_platform("plug", plug_first))
    assert len(found) >= 10
    assert _bound_as_charging(found) == set()


@pytest.mark.parametrize("plug_first", [True, False])
def test_a_real_charging_sensor_beside_it_is_kept(plug_first):
    """The name rules keep the last match: a plug after the real charging
    sensor must not replace it."""
    entries = _every_platform("plug", plug_first)
    for platform, _fn in hd._EV_CHARGER_PLATFORMS:
        entries.insert(0, _plain("binary_sensor.garage_box_charging",
                                 platform, f"{platform}-box",
                                 "battery_charging"))
    by_platform = {c.get("_platform"): c.get("ev_charging_sensor")
                   for c in _all(entries)}
    for platform in _bound_as_charging(_all(_every_platform(None, plug_first))):
        assert by_platform.get(platform) == \
            "binary_sensor.garage_box_charging", platform


class TestTheGuard:
    def _run(self, device_class, platform="x", key=None, uid="u"):
        result = {"ev_charging_sensor": PLUG, "ev_connected_sensor": PLUG}
        hd._reject_plug_as_charging(
            result, [_entry(PLUG, platform, uid, key, device_class, None)])
        return result

    def test_a_plug_is_dropped_and_stays_the_plug(self):
        result = self._run("plug")
        assert "ev_charging_sensor" not in result
        assert result["ev_connected_sensor"] == PLUG

    def test_go_e_car_connected_is_dropped(self):
        assert "ev_charging_sensor" not in self._run(
            None, "goecharger_mqtt", "car_1", "222819-binary_sensor-car-1")

    @pytest.mark.parametrize("dc", [None, "power", "battery_charging",
                                    "running", "connectivity"])
    def test_any_other_binary_is_kept(self, dc):
        assert self._run(dc)["ev_charging_sensor"] == PLUG

    def test_it_runs_at_the_choke_point(self):
        result = {"ev_charging_sensor": PLUG}
        hd.apply_charger_discovery_guards(
            result, [_entry(PLUG, "x", "u", None, "plug", None)])
        assert "ev_charging_sensor" not in result

    def test_an_entity_outside_the_unit_is_kept(self):
        result = {"ev_charging_sensor": "binary_sensor.elsewhere"}
        hd._reject_plug_as_charging(result, [])
        assert result == {"ev_charging_sensor": "binary_sensor.elsewhere"}


def test_plug_as_charging_reads_the_charge_only():
    entries = {S_PLUG: next(e for e in _syssi() if e.entity_id == S_PLUG),
               S_STATE: next(e for e in _syssi() if e.entity_id == S_STATE),
               M_PLUG: next(e for e in _marq() if e.entity_id == M_PLUG)}
    of = entries.get
    for eid in (S_PLUG, M_PLUG):
        assert hd.plug_as_charging({"ev_charging_sensor": eid}, of) == (
            "ev_charging_sensor",), eid
    assert hd.plug_as_charging({"ev_charging_sensor": S_STATE}, of) == ()
    assert hd.plug_as_charging({"ev_connected_sensor": S_PLUG}, of) == ()
    assert hd.plug_as_charging({"ev_charging_sensor": S_PLUG}) == ()
    assert hd.plug_as_charging(None) == ()


# ── a charger saved before the fix, on a real registry ──────────────────

async def _goe(hass, platform="goecharger_mqtt"):
    """syssi's (or marq24's) go-e in Home Assistant's own registries."""
    from homeassistant.helpers import device_registry as dr
    from homeassistant.helpers import entity_registry as er
    from custom_components.solar_energy_management.tests.ha_plugin import (
        MockConfigEntry,
    )
    entry = MockConfigEntry(domain=platform, title="go-e")
    entry.add_to_hass(hass)
    dreg, ereg = dr.async_get(hass), er.async_get(hass)
    dev = dreg.async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={(platform, "222819")},
        name="go-eCharger", manufacturer="go-e", model="Gemini")
    rows = (_syssi() if platform == "goecharger_mqtt" else _marq())
    for e in rows:
        dom, obj = e.entity_id.split(".", 1)
        row = ereg.async_get_or_create(
            dom, platform, e.unique_id, suggested_object_id=obj,
            config_entry=entry, device_id=dev.id,
            translation_key=e.translation_key,
            original_device_class=e.original_device_class,
            unit_of_measurement=e.unit_of_measurement, has_entity_name=True)
        if row.entity_id != e.entity_id:
            ereg.async_update_entity(row.entity_id, new_entity_id=e.entity_id)
        if dom == "binary_sensor":
            state, attrs = "on", {}
        elif e.entity_id == S_STATE:
            state, attrs = "complete", {"options": SYSSI_STATES,
                                        "device_class": "enum"}
        else:
            state, attrs = "16", {}
        hass.states.async_set(e.entity_id, state, attrs)


def _own_save(hass, **change):
    """What zero-config setup saved before #1577, through setup's own
    builder."""
    from custom_components.solar_energy_management import (
        build_discovered_charger_storage,
    )
    (found,) = hd.discover_all_ev_chargers_from_registry(hass)
    old = {**dict(found), **change}
    for k, v in change.items():
        if v is None:
            old.pop(k)
    return build_discovered_charger_storage({}, {}, old)[2]


def _heal(hass, chargers):
    from custom_components.solar_energy_management import (
        _fill_state_sensors_of_own_save,
    )
    return _fill_state_sensors_of_own_save(hass, chargers)


async def test_syssi_own_save_gets_both_sensors(hass):
    """The reporter's integration: setup saved no plug, and "Car
    connected" as the charge."""
    await _goe(hass)
    saved = _own_save(hass, ev_connected_sensor=None,
                      ev_charging_sensor=S_PLUG)
    assert not saved[0].get("ev_connected_sensor")
    healed = _heal(hass, saved)
    assert healed[0]["ev_connected_sensor"] == S_PLUG
    assert healed[0]["ev_charging_sensor"] == S_STATE
    assert {k: v for k, v in healed[0].items()
            if k not in ("ev_connected_sensor", "ev_charging_sensor")} == {
        k: v for k, v in saved[0].items() if k != "ev_charging_sensor"}
    assert _heal(hass, healed) is None


async def test_a_save_with_car_state_is_left_alone(hass):
    await _goe(hass)
    saved = _own_save(hass, ev_connected_sensor=None)
    assert saved[0]["ev_charging_sensor"] == S_STATE
    assert _heal(hass, saved) is None


def _values(d):
    return json.dumps(d or {}, sort_keys=True, default=dict)


async def test_syssi_own_save_heals_in_the_real_start_order(hass):
    """At a start the refs step runs first, then the heal. Three starts:
    the save ends with both sensors and stays there."""
    from custom_components.solar_energy_management.const import DOMAIN
    from custom_components.solar_energy_management.tests.ha_plugin import (
        MockConfigEntry,
    )
    await _goe(hass)
    saved = _own_save(hass, ev_connected_sensor=None,
                      ev_charging_sensor=S_PLUG)
    entry = MockConfigEntry(domain=DOMAIN, data={cr.LEGACY_KEY: saved})
    entry.add_to_hass(hass)
    cards = []
    for _start in range(3):
        cr.async_reconcile(hass, entry)
        for name in ("data", "options"):
            store = dict(getattr(entry, name) or {})
            healed = _heal(hass, store.get(cr.LEGACY_KEY))
            if healed is not None:
                store[cr.LEGACY_KEY] = healed
                hass.config_entries.async_update_entry(entry, **{name: store})
        merged = {**entry.data, **entry.options}
        (card,) = merged[cr.LEGACY_KEY]
        cards.append(card)
    assert cards[-1]["ev_connected_sensor"] == S_PLUG
    assert cards[-1]["ev_charging_sensor"] == S_STATE
    assert cards[-1] == cards[-2]
    assert S_PLUG not in _values({k: v for k, v in cards[-1].items()
                                  if k != "ev_connected_sensor"})


def _wizard_entry(hass, card, flat):
    from custom_components.solar_energy_management.const import DOMAIN
    from custom_components.solar_energy_management.tests.ha_plugin import (
        MockConfigEntry,
    )
    entry = MockConfigEntry(domain=DOMAIN, data={
        **flat, "solar_power_sensor": "sensor.pv",
        cr.LEGACY_KEY: [dict(card)]})
    entry.add_to_hass(hass)
    return entry


async def test_a_wizard_save_reads_car_state_at_the_next_start(hass, caplog):
    """The wizard prefilled "Car connected" as the charge and the user
    picked it as the plug too: the charge goes, whoever saved it, and the
    card reads what detection finds today."""
    await _goe(hass)
    card = {"id": "ev_charger", "name": "go-e",
            "ev_connected_sensor": S_PLUG, "ev_charging_sensor": S_PLUG,
            "ev_charging_power_sensor": SYSSI_TOTAL,
            "ev_current_control_entity": "number.go_echarger_222819_amp",
            "ev_charge_mode_entity": "select.go_echarger_222819_frc",
            "ev_charge_mode_start": "2", "ev_charge_mode_stop": "1"}
    flat = {k: v for k, v in card.items() if k.startswith("ev_")}
    entry = _wizard_entry(hass, card, flat)
    with caplog.at_level(logging.WARNING):
        (out,) = cr.async_reconcile(hass, entry)
    assert out["ev_charging_sensor"] == S_STATE
    assert out["ev_connected_sensor"] == S_PLUG
    assert entry.data.get("ev_charging_sensor") is None
    assert entry.data["ev_connected_sensor"] == S_PLUG
    assert entry.data["solar_power_sensor"] == "sensor.pv"
    assert "#1577" in caplog.text
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        again = cr.async_reconcile(hass, entry)
    assert again == [out]
    assert "#1577" not in caplog.text


async def test_marq24_save_keeps_the_plug_and_loses_the_charge(hass):
    """marq24's own save had the plug as both sensors."""
    await _goe(hass, platform="goecharger_api2")
    (found,) = hd.discover_all_ev_chargers_from_registry(hass)
    assert found["ev_connected_sensor"] == M_PLUG
    card = {"id": "ev_charger", "name": "go-e",
            "ev_connected_sensor": M_PLUG, "ev_charging_sensor": M_PLUG,
            "ev_charging_power_sensor": found["ev_charging_power_sensor"],
            "ev_current_control_entity": found["ev_current_control_entity"],
            "ev_charge_mode_entity": found["ev_charge_mode_entity"],
            "ev_charge_mode_start": "2", "ev_charge_mode_stop": "1"}
    entry = _wizard_entry(hass, card, {})
    (out,) = cr.async_reconcile(hass, entry)
    assert out["ev_connected_sensor"] == M_PLUG
    assert not out.get("ev_charging_sensor")
    assert M_PLUG not in _values({k: v for k, v in out.items()
                                  if k != "ev_connected_sensor"})
