"""(#1586) Every property a load can be given reaches the handler.

The ``update_device_config`` action checked the property name against a
list in its schema, and the handler checked it against a list of its own.
A property added to the handler only (the load's own tariff) was refused
by Home Assistant before the handler ran, so the three tariff rows of the
Devices screen could not be saved. The same thing happened before with
``hands_off``.

Both now read one list. Pinned here:

* the three tariff properties are taken, checked and stored;
* every property of the one list passes the schema, and an unknown one
  is refused by it;
* a property that passes the schema is one the handler knows.
"""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
import voluptuous as vol
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError

import custom_components.solar_energy_management as sem
from custom_components.solar_energy_management.coordinator.surplus_controller import (
    SurplusController,
)
from custom_components.solar_energy_management.features.device_registry import (
    UnifiedDeviceRegistry,
)

from .test_1523_cov_root_actions import call, registry_stand_in, running_sem

TARIFF = ("tariff_rate", "tariff_entity", "tariff_meter")
#: a value each property takes; the rest take any text
VALUES = {"tariff_rate": "0.25", "tariff_entity": "sensor.hp_price",
          "tariff_meter": "sensor.hp_meter", "critical": "true",
          "controllable": "true", "hands_off": "false", "comfort_offset": "1",
          "comfort_target": "21", "comfort_limit": "24"}


async def _load(hass, device=None):
    sem_ = await running_sem(hass)
    coordinator = sem_.coordinator
    registry = coordinator._device_registry = registry_stand_in("pool")
    coordinator._surplus_controller = MagicMock(spec=SurplusController)
    coordinator._surplus_controller.get_device.return_value = device
    return sem_, registry


async def _set(hass, prop, value):
    await call(hass, "update_device_config",
               {"device_id": "pool", "property": prop, "value": value})


# ── the tariff rows of the Devices screen ────────────────────────────────

@pytest.mark.parametrize("prop", TARIFF)
async def test_a_loads_own_tariff_is_stored(hass, prop):
    _sem, registry = await _load(hass)
    await _set(hass, prop, VALUES[prop])
    registry.async_update_device_goal.assert_awaited_once_with(
        "pool", prop, VALUES[prop])


async def test_an_empty_rate_is_stored_as_none(hass):
    _sem, registry = await _load(hass)
    await _set(hass, "tariff_rate", "")
    registry.async_update_device_goal.assert_awaited_once_with(
        "pool", "tariff_rate", "0.0")


@pytest.mark.parametrize("prop, value", [
    ("tariff_rate", "-0.1"), ("tariff_rate", "cheap"), ("tariff_rate", "inf"),
    ("tariff_entity", "switch.pool"), ("tariff_meter", "pool meter"),
])
async def test_a_tariff_value_that_cannot_be_one_is_refused_by_sem(hass, prop, value):
    """Refused by the handler, with SEM's own words, and nothing is stored."""
    _sem, registry = await _load(hass)
    with pytest.raises(ServiceValidationError) as err:
        await _set(hass, prop, value)
    assert err.value.translation_key == "invalid_device_property"
    assert err.value.translation_placeholders == {"property": f"{prop}={value}"}
    registry.async_update_device_goal.assert_not_awaited()


async def test_the_first_tariff_field_reloads_sem_for_the_cost_sensor(hass, monkeypatch):
    """The load's cost sensor exists only while it has its own tariff."""
    pool = SimpleNamespace(tariff_rate=0.0, tariff_entity="", tariff_meter="")
    sem_, registry = await _load(hass, device=pool)

    async def _stored(_device_id, prop, value):
        setattr(pool, prop, float(value))

    registry.async_update_device_goal.side_effect = _stored
    reloads = []
    monkeypatch.setattr(hass.config_entries, "async_schedule_reload", reloads.append)

    await _set(hass, "tariff_rate", "0.25")
    assert reloads == [sem_.entry.entry_id]

    await _set(hass, "tariff_rate", "0.30")           # still its own tariff
    assert reloads == [sem_.entry.entry_id]


# ── one list ─────────────────────────────────────────────────────────────

def test_the_one_list_is_what_a_screen_can_set():
    goals = UnifiedDeviceRegistry.ACTION_GOAL_PROPERTIES
    assert set(TARIFF) <= set(goals)
    # the one stored property with no row on any screen stays out
    assert set(UnifiedDeviceRegistry.GOAL_PROPERTIES) - set(goals) == {"start_reserve_w"}
    properties = sem.device_config_properties()
    assert len(properties) == len(set(properties))
    assert set(properties) == set(goals) | {
        "critical", "controllable", "hands_off", "control_mode", "depends_on"}


@pytest.mark.parametrize("prop", sem.device_config_properties())
async def test_the_schema_passes_every_property_of_the_list(hass, prop):
    """Home Assistant must not refuse a name the handler knows. What the
    handler then does with the value is its own business."""
    await _load(hass)
    try:
        await _set(hass, prop, VALUES.get(prop, "sensor.x"))
    except vol.Invalid as err:                     # the schema refused it
        pytest.fail(f"{prop} is refused by the schema: {err}")
    except HomeAssistantError as err:              # the handler answered
        # ...and not with "I do not know this property" (its last branch)
        unknown = (getattr(err, "translation_key", "") == "invalid_device_property"
                   and (err.translation_placeholders or {}).get("property") == prop)
        assert not unknown, f"{prop} passes the schema but the handler does not know it"


async def test_the_schema_refuses_a_property_nobody_knows(hass):
    _sem, registry = await _load(hass)
    for unknown in ("start_reserve_w", "colour"):
        with pytest.raises(vol.Invalid):
            await _set(hass, unknown, "1")
    registry.async_update_device_goal.assert_not_awaited()


# ── the one-call registration, the sibling action ────────────────────────

#: every goal field ``register_surplus_device`` takes, with a value it accepts
AT_REGISTRATION = {
    "daily_min_runtime_min": 30, "top_up_policy": "cheap_hours",
    "stop_entity": "sensor.pool_temp", "stop_at": 28,
    "daily_max_runtime_min": 240, "battery_assist_enabled": True,
    "battery_eligible_overnight": False, "schedule_entity": "schedule.pool",
    "schedule_mode": "surplus", "phase": "L2",
}


def test_the_table_of_these_tests_is_the_actions_own():
    assert {str(field) for field in sem._register_goal_schema()} == set(AT_REGISTRATION)


async def test_registration_stores_every_goal_field_its_schema_takes(hass):
    """The handler read its goal names from a list of its own. A field in
    the schema and not in that list was taken and silently dropped."""
    sem_ = await running_sem(hass)
    registry = sem_.coordinator._device_registry = registry_stand_in()
    registry.async_register_service_device.return_value = {"device_id": "pool"}

    await call(hass, "register_surplus_device", {
        "device_id": "pool", "entity_id": "switch.pool", **AT_REGISTRATION})

    registry.seed_goals.assert_called_once()
    device_id, stored = registry.seed_goals.call_args.args
    assert device_id == "pool" and set(stored) == set(AT_REGISTRATION)
    assert stored["schedule_entity"] == "schedule.pool"
    assert stored["schedule_mode"] == "surplus" and stored["phase"] == "L2"


@pytest.mark.parametrize("field", ["comfort_entity", "tariff_rate", "colour"])
async def test_registration_refuses_a_field_its_schema_does_not_take(hass, field):
    sem_ = await running_sem(hass)
    registry = sem_.coordinator._device_registry = registry_stand_in()
    with pytest.raises(vol.Invalid):
        await call(hass, "register_surplus_device", {
            "device_id": "pool", "entity_id": "switch.pool", field: "sensor.x"})
    registry.seed_goals.assert_not_called()


@pytest.mark.parametrize("field, bad", [
    ("phase", "x"), ("schedule_mode", "always"), ("schedule_entity", "switch.pool"),
    ("daily_min_runtime_min", 2000), ("daily_max_runtime_min", -1),
    ("top_up_policy", "whenever"), ("stop_at", "warm"),
    ("battery_assist_enabled", "maybe"),
])
async def test_registration_refuses_a_value_the_field_cannot_hold(hass, field, bad):
    """The table moved; each field's own check came with it."""
    sem_ = await running_sem(hass)
    registry = sem_.coordinator._device_registry = registry_stand_in()
    with pytest.raises(vol.Invalid):
        await call(hass, "register_surplus_device", {
            "device_id": "pool", "entity_id": "switch.pool", field: bad})
    registry.seed_goals.assert_not_called()
