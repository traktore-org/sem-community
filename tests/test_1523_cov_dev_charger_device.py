"""#1523 — a service-driven charger: its registers, its failsafe and its failures.

Proves how the charger device finds the box's session-energy and
energy-target sensors (same device, same name, one unique prefix), what a
standing quota is, and that a start, a stop, a park, a hand-back and both
failsafe arms send exactly the expected calls — and only log when the box
refuses one.
"""
from __future__ import annotations

import asyncio
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from homeassistant.helpers import device_registry as dr, entity_registry as er

from custom_components.solar_energy_management.devices import base as B
from custom_components.solar_energy_management.devices.base import (
    CurrentControlDevice,
)
from custom_components.solar_energy_management.tests.ha_plugin import MockConfigEntry

BRAND = "wbx"
POWER = "sensor.wbx_charging_power"


def _charger(hass, **kw):
    kw.setdefault("charger_service", f"{BRAND}.set_current")
    return CurrentControlDevice(
        hass=hass, device_id="ev_charger", name="Box", priority=5,
        min_current=6.0, max_current=16.0, phases=3, voltage=230.0, **kw)


# ── the box's own registers (real registries) ──────────────────────────────


@pytest.fixture
def on_device(hass):
    """Register entities on one device; returns add(entity_id, state)."""
    entry = MockConfigEntry(domain=BRAND, entry_id="wbx-1")
    entry.add_to_hass(hass)
    device = dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={(BRAND, "box")}, name="Box")

    def add(entity_id, state=None):
        domain, obj = entity_id.split(".", 1)
        made = er.async_get(hass).async_get_or_create(
            domain, BRAND, obj, suggested_object_id=obj, device_id=device.id)
        assert made.entity_id == entity_id
        if state is not None:
            hass.states.async_set(entity_id, state)
    return add


def test_registers_are_found_on_the_power_sensors_own_device(hass, on_device):
    on_device(POWER, "0")
    on_device("sensor.box_a_session_energy", "3.2")
    on_device("sensor.box_a_energy_target", "5")
    dev = _charger(hass, power_entity_id=POWER)
    assert dev._session_energy_sensor_id() == "sensor.box_a_session_energy"
    assert dev._energy_target_sensor_id() == "sensor.box_a_energy_target"
    assert dev._box_session_kwh() == 3.2
    assert dev._standing_quota_kwh(3.2) == 5.0      # the box still honours 5 kWh
    assert dev._standing_quota_kwh(5.0) is None     # met: nothing stands
    assert dev._standing_quota_kwh(None) is None

    # a positive find is cached: the registry is not asked again
    er.async_get(hass).async_remove("sensor.box_a_session_energy")
    assert dev._session_energy_sensor_id() == "sensor.box_a_session_energy"


def test_registers_are_found_by_the_power_sensors_name(hass):
    hass.states.async_set(POWER, "0")
    hass.states.async_set("sensor.wbx_session_energy", "n/a")
    dev = _charger(hass, power_entity_id=POWER)
    assert dev._session_energy_sensor_id() == "sensor.wbx_session_energy"
    assert dev._box_session_kwh() is None           # reads no number
    assert dev._standing_quota_kwh(1.0) is None     # and no target register


def test_registers_are_found_by_one_unique_prefix(hass):
    hass.states.async_set("sensor.wbx_garage_session_energy", "1.5")
    hass.states.async_set("sensor.wbx_garage_energy_target", "bad")
    dev = _charger(hass, power_entity_id="sensor.wbx_p")
    assert dev._session_energy_sensor_id() == "sensor.wbx_garage_session_energy"
    assert dev._energy_target_sensor_id() == "sensor.wbx_garage_energy_target"
    assert dev._box_session_kwh() == 1.5
    assert dev._standing_quota_kwh(1.5) is None     # the target reads no number


def test_two_boxes_with_one_prefix_are_not_guessed(hass):
    hass.states.async_set("sensor.wbx_garage_session_energy", "1.5")
    hass.states.async_set("sensor.wbx_carport_session_energy", "9.0")
    dev = _charger(hass, power_entity_id="sensor.wbx_p")
    assert dev._session_energy_sensor_id() is None
    assert dev._box_session_kwh() is None


def test_a_charger_without_a_power_sensor_has_no_registers(hass):
    dev = _charger(hass)
    assert dev._session_energy_sensor_id() is None
    assert dev._box_session_kwh() is None
    assert dev._standing_quota_kwh(2.0) is None


def test_an_unreadable_registry_finds_nothing(hass, monkeypatch):
    def boom(_hass):
        raise RuntimeError("registry not ready")
    monkeypatch.setattr(er, "async_get", boom)
    dev = _charger(hass, power_entity_id=POWER)
    assert dev._session_energy_sensor_id() is None


# ── service calls (recorded stand-in) ──────────────────────────────────────


class _Hass:
    """Records every service call; ``refuse`` names services that raise."""

    def __init__(self, services=("set_failsafe", "set_energy", "enable", "disable")):
        self.data = {}
        self.calls: list = []
        self.refuse: set = set()
        self.have = set(services)
        self.by_id: dict = {}
        self.states = MagicMock()
        self.states.get = self.by_id.get
        self.states.async_all = MagicMock(side_effect=lambda _d=None: list(self.by_id.values()))
        self.states.async_entity_ids = MagicMock(return_value=[])
        self.services = MagicMock()
        self.services.has_service = lambda _domain, service: service in self.have
        self.services.async_call = AsyncMock(side_effect=self._call)

    async def _call(self, domain, service, data=None, **_kw):
        if service in self.refuse:
            raise RuntimeError(f"{service} refused")
        self.calls.append((domain, service, dict(data or {})))

    def state(self, entity_id, state, **attrs):
        self.by_id[entity_id] = SimpleNamespace(
            entity_id=entity_id, state=state, attributes=attrs)


@pytest.fixture
def box(monkeypatch):
    hass = _Hass()
    dev = _charger(hass)
    dev.naps = []

    async def nap(seconds):
        dev.naps.append(seconds)
    monkeypatch.setattr(asyncio, "sleep", nap)
    monkeypatch.setattr(er, "async_get", MagicMock(side_effect=RuntimeError("none")))
    return dev


async def test_a_refused_failsafe_arm_is_a_warning(box, caplog):
    box.hass.refuse.add("set_failsafe")
    with caplog.at_level(logging.WARNING, logger=B.__name__):
        await box.arm_failsafe()
        await box.arm_failsafe_off()
    assert box.hass.calls == []
    assert "Failed to set charger failsafe: set_failsafe refused" in caplog.text
    assert "Failed to arm the dead-man's-off failsafe: set_failsafe refused" in caplog.text


def test_failsafe_readback_needs_the_brands_own_sensor(box):
    box.hass.state("binary_sensor.other_state", "on")           # no failsafe attrs
    box.hass.state("binary_sensor.abc_failsafe", "on",
                   fallback_current=6, failsafe_timeout=30)     # another brand
    assert box._failsafe_readback_state() is None
    box.hass.state(f"binary_sensor.{BRAND}_failsafe", "on",
                   fallback_current=0, failsafe_timeout=10)
    assert box._failsafe_readback_state().entity_id == f"binary_sensor.{BRAND}_failsafe"

    box.hass.states.async_all = MagicMock(side_effect=RuntimeError("stopping"))
    assert box._failsafe_readback_state() is None


def test_a_failsafe_readback_that_is_no_number_says_nothing(box, caplog):
    box.hass.state(f"binary_sensor.{BRAND}_failsafe", "on",
                   fallback_current="n/a", failsafe_timeout="n/a")
    with caplog.at_level(logging.WARNING, logger=B.__name__):
        box._failsafe_readback()
    assert "refuses a 0 A fallback" not in caplog.text
    assert not getattr(box, "_deadman_refused_logged", False)


async def test_an_energy_target_that_reads_no_number_is_not_a_held_guard(box):
    box.power_entity_id = POWER
    box.hass.state("sensor.wbx_energy_target", "n/a")
    await box.ensure_energy_guard_released()
    assert box.hass.calls == []


async def test_a_held_guard_is_released_with_one_set_energy_zero(box):
    box._idle_guard_armed = True
    await box.ensure_energy_guard_released()
    assert box.hass.calls == [(BRAND, "set_energy", {"energy": 0})]
    assert box._idle_guard_armed is False


async def test_a_guard_release_the_box_cannot_take(box, caplog):
    box._idle_guard_armed = True
    box.hass.have.discard("set_energy")
    await box.ensure_energy_guard_released()
    assert box.hass.calls == [] and box._idle_guard_armed is True

    box.hass.have.add("set_energy")
    box.hass.refuse.add("set_energy")
    with caplog.at_level(logging.WARNING, logger=B.__name__):
        await box.ensure_energy_guard_released()
    assert "stale energy-target guard release failed (set_energy refused)" in caplog.text
    assert box._idle_guard_armed is True


async def test_a_start_service_gets_the_device_id(box):
    box.start_service = f"{BRAND}.resume"
    box.start_service_data = {"mode": "go"}
    box.service_device_id = "dev-1"
    await box.start_session()
    assert box.hass.calls == [(BRAND, "resume", {"mode": "go", "device_id": "dev-1"})]
    assert box._session_active is True


async def test_a_pilot_cycle_disables_waits_and_enables(box):
    box.needs_pilot_cycle = True
    box.arm_failsafe_enabled = False
    await box.start_session(energy_target_kwh=0)
    assert box.hass.calls == [(BRAND, "set_energy", {"energy": 0}),
                              (BRAND, "disable", {}),
                              (BRAND, "enable", {})]
    assert box.naps == [3]


async def test_a_refused_start_is_an_error_and_no_session(box, caplog):
    box.arm_failsafe_enabled = False
    box.hass.refuse.add("enable")
    with caplog.at_level(logging.ERROR, logger=B.__name__):
        await box.start_session()
    assert "Failed to start session on Box: enable refused" in caplog.text
    assert box._session_active is False


async def test_a_stop_service_gets_the_device_id(box):
    box.stop_service = f"{BRAND}.pause"
    box.stop_service_data = {}
    box.service_device_id = "dev-1"
    box.arm_failsafe_enabled = False
    await box.stop_session()
    assert box.hass.calls[0] == (BRAND, "pause", {"device_id": "dev-1"})
    assert all(call[1] != "disable" for call in box.hass.calls)


async def test_a_stop_without_the_brands_disable_says_so(box, caplog):
    box.hass.have = {"set_current"}
    with caplog.at_level(logging.WARNING, logger=B.__name__):
        await box.stop_session()
    assert f"{BRAND}.disable service is not registered" in caplog.text
    assert all(call[1] != "disable" for call in box.hass.calls)


async def test_a_refused_park_is_an_error_and_not_remembered(box, caplog):
    box.hass.refuse.update({"disable", "set_failsafe"})
    with caplog.at_level(logging.DEBUG, logger=B.__name__):
        await box.park_off()
    assert "park_off(Box): disable failed: disable refused" in caplog.text
    assert not getattr(box, "_sem_parked", False)
    assert box._session_active is False


async def test_park_survives_a_dead_man_arm_that_raises(box, monkeypatch, caplog):
    monkeypatch.setattr(box, "arm_failsafe_off",
                        AsyncMock(side_effect=RuntimeError("no socket")))
    with caplog.at_level(logging.DEBUG, logger=B.__name__):
        await box.park_off()
    assert box.hass.calls[0] == (BRAND, "disable", {})
    assert "park_off(Box): dead-man arm skipped: no socket" in caplog.text


async def test_hand_back_sends_the_start_service_with_the_device_id(box, monkeypatch, caplog):
    box._sem_parked = True
    box.start_service = f"{BRAND}.resume"
    box.start_service_data = {}
    box.service_device_id = "dev-1"
    monkeypatch.setattr(box, "arm_failsafe",
                        AsyncMock(side_effect=RuntimeError("no socket")))
    with caplog.at_level(logging.DEBUG, logger=B.__name__):
        said = await box.release_to_user(reason="removal")
    assert box.hass.calls == [(BRAND, "resume", {"device_id": "dev-1"})]
    assert said is not None and f"{BRAND}.resume" in said
    assert "failsafe reset skipped: no socket" in caplog.text
    assert box._sem_parked is False


async def test_hand_back_with_nothing_to_undo_says_nothing(box, monkeypatch):
    box._sem_parked = True
    box.hass.have = set()                              # no enable, no failsafe
    monkeypatch.setattr(box, "arm_failsafe",
                        AsyncMock(side_effect=RuntimeError("no socket")))
    assert await box.release_to_user(reason="disable") is None
    assert box.hass.calls == []
    assert box._sem_parked is False                    # the record is cleared


# ── the command ledger never blocks a write ────────────────────────────────


def test_a_ledger_that_cannot_be_written_is_only_logged(caplog):
    class Frozen:
        __slots__ = ()
    B.commit_command(Frozen(), None)                   # nothing prepared
    with caplog.at_level(logging.DEBUG, logger=B.__name__):
        B.commit_command(Frozen(), {"service": "x.y"})
    assert "command ledger record failed" in caplog.text
