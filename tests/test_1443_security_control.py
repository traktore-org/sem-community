"""#1443 — a security device is never a load, whichever way the row reaches it.

The 2.3.0 review found three open doors: a control mapping by SERVICE
(`camera.turn_off`, no entity to judge), the heat-pump relay fields, and the
load manager's own write seam. One predicate, `is_security_control`, now
answers for the whole control row; these tests pin every entry to it.
"""
from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from homeassistant.exceptions import ServiceValidationError

from custom_components import solar_energy_management as pkg
from custom_components.solar_energy_management.features import (
    load_device_discovery as LDD,
)
from custom_components.solar_energy_management.features.load_management import (
    LoadManagementCoordinator,
)

from .test_1419_opt_in_control import DEVICES, _patch_registry


# -- the predicate ------------------------------------------------------------

@pytest.mark.parametrize("service, expected", [
    ("camera.turn_off", True),
    ("alarm_control_panel.alarm_disarm", True),
    ("siren.turn_on", True),
    ("lock.lock", True),
    ("LOCK.unlock", True),
    (" camera.snapshot ", True),
    ("keba.set_current", False),
    ("switch.turn_off", False),
    ("number.set_value", False),
    ("", False),
    (None, False),
])
def test_a_security_service_is_judged_by_its_domain(service, expected):
    assert LDD.is_security_service(service) is expected


@pytest.mark.parametrize("control, expected", [
    ({"type": "service", "service": "camera.turn_off"}, True),
    ({"type": "service", "service": "lock.lock", "param": "current"}, True),
    ({"type": "service", "service": "keba.set_current"}, False),
    ({"type": "switch", "entity": "switch.voortuin_camera_enabled"}, True),
    ({"type": "switch", "entity": "switch.dishwasher"}, False),
    # a service whose parameter carries the entity
    ({"type": "service", "service": "homeassistant.turn_off",
      "param": "entity_id", "shed_value": "camera.voortuin"}, True),
    ({"type": "service", "service": "homeassistant.turn_on",
      "param": "entity_id", "restore_value": ["switch.dishwasher",
                                              "switch.voortuin_camera_enabled"]}, True),
    # an entity in the data / target block
    ({"type": "service", "service": "homeassistant.turn_off",
      "data": {"entity_id": "alarm_control_panel.house"}}, True),
    ({"type": "service", "service": "homeassistant.turn_off",
      "target": {"entity_id": "switch.dishwasher"}}, False),
    ({}, False),
    (None, False),
    ("camera.turn_off", False),   # not a row: decides nothing
])
def test_a_control_row_is_judged_whole(monkeypatch, control, expected):
    _patch_registry(monkeypatch, DEVICES)
    assert LDD.is_security_control(MagicMock(), control) is expected


# -- entry 1: the control-mapping service -----------------------------------

def _validate(**kw):
    args = dict(control_entity="", control_type="switch", service=None,
                param=None, shed_value=None, restore_value=None)
    args.update(kw)
    return pkg._refuse_security_mapping(MagicMock(), **args)


def test_the_mapping_service_refuses_a_security_service(monkeypatch):
    _patch_registry(monkeypatch, DEVICES)
    with pytest.raises(ServiceValidationError):
        _validate(control_type="service", service="camera.turn_off")


def test_the_mapping_service_refuses_a_security_entity_in_a_service_param(monkeypatch):
    _patch_registry(monkeypatch, DEVICES)
    with pytest.raises(ServiceValidationError):
        _validate(control_type="service", service="homeassistant.turn_off",
                  param="entity_id", shed_value="camera.voortuin")


def test_the_mapping_service_still_refuses_a_security_entity(monkeypatch):
    _patch_registry(monkeypatch, DEVICES)
    with pytest.raises(ServiceValidationError):
        _validate(control_entity="switch.voortuin_camera_enabled")


def test_the_mapping_service_allows_a_plain_load(monkeypatch):
    _patch_registry(monkeypatch, DEVICES)
    _validate(control_entity="switch.dishwasher")
    _validate(control_type="service", service="keba.set_current", param="current")


# -- entry 2: a saved mapping is re-checked at boot -------------------------

def test_the_boot_check_reads_the_whole_saved_mapping():
    import inspect
    from custom_components.solar_energy_management.features import device_registry
    src = inspect.getsource(device_registry.UnifiedDeviceRegistry)
    assert "is_security_control(" in src, (
        "the saved-mapping boot check must judge a service mapping too (#1443)")


# -- entry 3: the load manager's write seam ---------------------------------

def _lm(monkeypatch):
    lm = LoadManagementCoordinator.__new__(LoadManagementCoordinator)
    lm.hass = SimpleNamespace(services=SimpleNamespace(async_call=MagicMock()))
    calls = []

    async def _call(domain, service, data, blocking=True):
        calls.append((domain, service, dict(data)))

    lm.hass.services.async_call = _call
    lm._observer_mode = False
    lm._devices = {"d": {"friendly_name": "d"}}
    lm.withheld_commands = []
    lm._charger_claimed_entities = lambda: set()
    return lm, calls


@pytest.mark.parametrize("domain, service, data", [
    ("camera", "turn_off", {}),
    ("lock", "lock", {"entity_id": "lock.front_door"}),
    ("alarm_control_panel", "alarm_disarm", {}),
    ("homeassistant", "turn_off", {"entity_id": "camera.voortuin"}),
    ("switch", "turn_off", {"entity_id": "switch.voortuin_camera_enabled"}),
])
def test_the_write_seam_never_sends_to_a_security_device(monkeypatch, domain, service, data):
    _patch_registry(monkeypatch, DEVICES)
    lm, calls = _lm(monkeypatch)
    sent = asyncio.run(lm._send("d", domain, service, data))
    assert sent is False and calls == [], (
        f"{domain}.{service} {data} reached the hardware (#1443)")


def test_the_write_seam_still_sends_a_plain_load(monkeypatch):
    _patch_registry(monkeypatch, DEVICES)
    lm, calls = _lm(monkeypatch)
    assert asyncio.run(lm._send("d", "switch", "turn_off",
                                {"entity_id": "switch.dishwasher"})) is True
    assert calls == [("switch", "turn_off", {"entity_id": "switch.dishwasher"})]


# -- entry 4: a device's own send seam (heat-pump relays saved earlier) ------

def test_the_device_send_seam_refuses_a_camera_entity(monkeypatch):
    from custom_components.solar_energy_management.devices.base import (
        ControllableDevice,
    )
    _patch_registry(monkeypatch, DEVICES)
    me = SimpleNamespace(hass=MagicMock(), name="Pump", device_id="hp")
    sent = asyncio.run(ControllableDevice.send(
        me, "switch", "turn_off", {"entity_id": "switch.voortuin_camera_enabled"}))
    assert sent is False


def test_the_device_send_seam_leaves_a_cable_lock_to_its_charger(monkeypatch):
    from custom_components.solar_energy_management.devices.base import (
        _names_security_entity,
    )
    _patch_registry(monkeypatch, DEVICES)
    h = MagicMock()
    assert _names_security_entity(h, {"entity_id": "switch.dishwasher"}) is False
    assert _names_security_entity(h, {"entity_id": ["switch.dishwasher", "camera.voortuin"]}) is True
    # an unmarked lock on its own device is a user-chosen appliance: not refused here
    assert _names_security_entity(h, {"entity_id": "switch.washer2"}) is False
    assert _names_security_entity(None, {"entity_id": "camera.voortuin"}) is False


# -- entry 5: the heat pump options forms ------------------------------------

def test_the_heat_pump_form_refuses_a_camera_switch_or_a_security_service(monkeypatch):
    from custom_components.solar_energy_management import config_flow
    _patch_registry(monkeypatch, DEVICES)
    h = MagicMock()
    hits = config_flow._heat_pump_hits_security
    assert hits(h, {"heat_pump_relay1_entity": "switch.voortuin_camera_enabled"}) is True
    assert hits(h, {"heat_pump_relay2_entity": "switch.alarm_chime"}) is True
    assert hits(h, {"heat_pump_sg_ready_service": "siren.turn_on"}) is True
    assert hits(h, {"heat_pump_relay1_entity": "switch.dishwasher",
                    "heat_pump_sg_ready_service": "keba.set_current"}) is False
    assert hits(h, {}) is False


def test_both_heat_pump_forms_ask_it():
    import inspect
    from custom_components.solar_energy_management import config_flow
    assert inspect.getsource(config_flow).count("_heat_pump_hits_security(self.hass") == 2


def test_the_error_exists_in_every_language():
    import json
    import pathlib
    root = pathlib.Path(pkg.__file__).parent
    for name in ["strings.json"] + sorted(p.as_posix() for p in
                                            (root / "translations").glob("*.json")):
        path = root / name if not name.startswith("/") else pathlib.Path(name)
        data = json.loads(path.read_text(encoding="utf-8"))
        assert data["options"]["error"]["heat_pump_security_device"], path
