"""A child device is never asked for a field it does not have.

Home Assistant's ``ChildDeviceEntry`` has no model, manufacturer or
``via_device_id``. Asking one for them goes through a compatibility shim that
walks the call stack on every access, logs a deprecation, and stops working
in Home Assistant 2027.9. SEM's device scans ask once per sensor, so on a
house with child devices the walk ran hundreds of times on the event loop.

These tests stand a child device in the registry that fails when it is asked
for such a field, and run the scans over it.
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest
from custom_components.solar_energy_management import hardware_detection as hd
from custom_components.solar_energy_management.utils import device_fields
from custom_components.solar_energy_management.utils.device_fields import (
    device_only_field,
)

ONLY_ON_FULL_DEVICES = ("model", "model_id", "manufacturer", "via_device_id")


class _Child:
    """Stands in for ``ChildDeviceEntry``: asking for a full-device field fails."""

    def __init__(self, **fields):
        self.__dict__.update(fields)

    def __getattr__(self, name):
        if name in ONLY_ON_FULL_DEVICES:
            pytest.fail(f"a child device was asked for .{name}")
        raise AttributeError(name)


@pytest.fixture(autouse=True)
def _child_class(monkeypatch):
    # every supported Home Assistant, with or without child devices
    monkeypatch.setattr(device_fields, "_CHILD", _Child)


class _Registry:
    def __init__(self, items):
        self._items = items

    def async_get(self, key):
        return self._items.get(key)


def test_child_device_answers_none_without_being_asked():
    child = _Child(name="Channel 1")
    for field in ONLY_ON_FULL_DEVICES:
        assert device_only_field(child, field) is None


def test_full_device_still_answers():
    device = SimpleNamespace(model="Boiler 300", via_device_id="hub")
    assert device_only_field(device, "model") == "Boiler 300"
    assert device_only_field(device, "via_device_id") == "hub"
    assert device_only_field(device, "model_id") is None
    assert device_only_field(None, "model") is None


def test_device_and_area_of_a_sensor_on_a_child_device():
    ent_reg = _Registry({"sensor.tank": SimpleNamespace(device_id="c1", area_id=None)})
    dev_reg = _Registry({"c1": _Child(name="Tank", name_by_user=None, area_id="cellar")})
    assert hd._device_and_area(ent_reg, dev_reg, "sensor.tank") == ("c1", "cellar", "Tank")


def test_device_and_area_keeps_the_model_of_a_full_device():
    ent_reg = _Registry({"sensor.tank": SimpleNamespace(device_id="d1", area_id="cellar")})
    dev_reg = _Registry({"d1": SimpleNamespace(
        name="Heater", name_by_user="Boiler", area_id=None, model="Tank 300")})
    assert hd._device_and_area(ent_reg, dev_reg, "sensor.tank") == (
        "d1", "cellar", "Boiler Heater Tank 300")
