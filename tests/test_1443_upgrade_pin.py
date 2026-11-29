"""#1443 — the upgrade pin on ``peak_only`` covers only what SEM controlled.

The #805 freeze keeps an upgraded install's peak shedding by pinning the
devices it already knows at the old default. It used to read EVERY store key
that names a device — a priority set on the dashboard card, a goal, a rated
power — so a device the user never opted in could be pinned on the next boot.
Now only a record of CONTROL pins: a control mapping, a controllable/critical
choice, or a record in the shed ledger. Never a security device.
"""
from __future__ import annotations

from custom_components.solar_energy_management.features import device_registry as DR


def _ids(data, shed=(), *, security=()):
    return DR._control_record_ids(
        data, shed, is_security=lambda ctrl: ctrl.get("entity") in security)


def test_only_a_record_of_control_pins():
    data = {
        "priority_overrides": {"only_priority": 3},
        "device_goals": {"only_goal": {"x": 1}},
        "rated_power_overrides": {"only_rating": 900},
        "dependencies": {"only_dep": ["a"]},
        "mappings": {"mapped": {"type": "switch", "entity": "switch.pump"}},
        "controllable_overrides": {"chosen": True},
        "critical_overrides": {"fridge": True},
    }
    assert sorted(_ids(data)) == ["chosen", "fridge", "mapped"]


def test_a_shed_record_pins_too():
    assert _ids({}, shed=["was_shed"]) == ["was_shed"]


def test_a_security_mapping_never_pins():
    data = {"mappings": {
        "cam": {"type": "switch", "entity": "switch.voortuin_camera_enabled"},
        "pump": {"type": "switch", "entity": "switch.pump"}}}
    assert _ids(data, security={"switch.voortuin_camera_enabled"}) == ["pump"]


def test_a_mapping_that_is_not_a_dict_is_ignored():
    assert _ids({"mappings": {"odd": "x"}, "controllable_overrides": None}) == []


def test_pinning_still_fills_only_a_missing_key():
    overrides = {"mapped": "off"}
    assert DR._freeze_known_control_modes(overrides, ["mapped", "new"]) == ["new"]
    assert overrides == {"mapped": "off", "new": DR.LEGACY_DISCOVERED_CONTROL_MODE}
