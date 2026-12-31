"""#1523 — a charger adapter when a reading fails, and the wallbox pause switch.

Proves that a reading that raises never ends the cycle and never reads as
"stopped", that a refused probe or repair is logged and not raised, and that
the wallbox adapter finds its pause switch on the charger's own device and
sends exactly one switch call to it.
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock, patch


from custom_components.solar_energy_management.coordinator import repair_issues
from custom_components.solar_energy_management.coordinator.charger_adapters import (
    base as adapter_base,
    wallbox as wallbox_mod,
)
from custom_components.solar_energy_management.coordinator.charger_adapters.generic import (
    GenericAdapter,
)
from custom_components.solar_energy_management.coordinator.charger_adapters.wallbox import (
    WallboxAdapter,
)
from custom_components.solar_energy_management.coordinator.watts_per_amp import (
    WattsPerAmpLearner,
)

SWITCH = "switch.box_charging"
NUMBER = "number.box_current"
SELECT = "select.box_mode"
STATUS = "sensor.box_status"
BUTTON = "button.box_resume"
T0 = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)


class _States:
    """Entity states; an id in ``broken`` raises when it is read."""

    def __init__(self):
        self.by_id: dict = {}
        self.broken: set = set()

    def set(self, eid, state, changed=T0, **attrs):
        self.by_id[eid] = SimpleNamespace(
            entity_id=eid, state=state, attributes=attrs, last_changed=changed)

    def get(self, eid):
        if eid in self.broken:
            raise RuntimeError(f"{eid} cannot be read")
        return self.by_id.get(eid)


def _device(**kw):
    hass = SimpleNamespace(states=_States(), data={})
    dev = SimpleNamespace(
        hass=hass, name="Box", device_id="box", charger_id="box",
        start_stop_entity=None, current_entity_id=None,
        charger_service_entity_id=None, charging_status_entity=None,
        min_current=6, max_current=16, phases=3, voltage=230,
        _session_active=False, sent=[])

    async def send(domain, service, data=None, why=""):
        dev.sent.append((domain, service, dict(data or {})))
        return True
    dev.send = send
    for key, value in kw.items():
        setattr(dev, key, value)
    return dev


def _power(**kw):
    return SimpleNamespace(**kw)


# ── readings that are no number, or that raise ─────────────────────────────


def test_a_power_value_that_is_no_number_counts_as_a_draw():
    adapter = GenericAdapter(_device())
    assert adapter._draw_measured(_power(power_known=True, power_w="n/a")) is True
    assert adapter._draw_measured(
        _power(power_known=False, power_w=0.0, power_raw_w="n/a")) is True
    assert adapter._draw_measured(
        _power(power_known=True, power_w=0.0, power_raw_w=0.0)) is False


def test_an_unreadable_enable_switch_falls_through_to_the_current_number():
    dev = _device(start_stop_entity=SWITCH, current_entity_id=NUMBER)
    dev.hass.states.broken.add(SWITCH)
    dev.hass.states.set(NUMBER, "0")
    assert GenericAdapter(dev)._stopped_control() == NUMBER


def test_a_stop_select_that_is_a_helper_is_not_the_devices_word():
    helper = "input_select.box_mode"
    dev = _device(current_entity_id=NUMBER)
    dev.stop_select = lambda: (helper, "Stop")
    dev.hass.states.set(helper, "Stop", options=["Stop", "Go"])
    dev.hass.states.set(NUMBER, "0")
    adapter = GenericAdapter(dev)
    assert adapter.stop_reads_held() is True
    assert adapter._stopped_control() is None


def test_a_stop_spell_needs_readable_times():
    dev = _device(charging_status_entity=STATUS)
    adapter = GenericAdapter(dev)
    dev.hass.states.set(SWITCH, "off")
    dev.hass.states.set(STATUS, "charging")
    assert adapter._stop_spell(SWITCH) == (SWITCH, T0, STATUS, T0)

    dev.hass.states.set(STATUS, "charging", changed="yesterday")
    assert adapter._stop_spell(SWITCH) is None     # status time unreadable

    dev.hass.states.broken.add(STATUS)
    assert adapter._stop_spell(SWITCH) is None     # status read raises

    del dev.hass                                   # no hass at all
    assert adapter._stop_spell(SWITCH) is None


def test_only_a_real_entity_can_report_for_the_device():
    dev = _device()
    adapter = GenericAdapter(dev)
    assert adapter._device_reports(None) is False
    assert adapter._device_reports("box_charging") is False
    dev.hass.states.broken.add(SWITCH)
    assert adapter._device_reports(SWITCH) is False
    dev.hass.states.broken.clear()
    dev.hass.states.set(SWITCH, "off")
    assert adapter._device_reports(SWITCH) is True


def test_stop_reads_held_has_no_answer_without_a_clear_reading():
    dev = _device()
    adapter = GenericAdapter(dev)
    assert adapter.stop_reads_held() is None       # no select stop at all

    def boom():
        raise RuntimeError("no registry")
    dev.stop_select = boom
    assert adapter.stop_reads_held() is None       # resolving it raises

    dev.stop_select = lambda: (SELECT, "Stop")
    dev.hass.states.broken.add(SELECT)
    assert adapter.stop_reads_held() is None       # reading it raises

    dev.hass.states.broken.clear()
    dev.hass.states.set(SELECT, "Stop")            # lists no options
    assert adapter.stop_reads_held() is None

    dev.hass.states.set(SELECT, "Go", options=["Stop", "Go"])
    assert adapter.stop_reads_held() is False


def test_a_resume_button_that_cannot_be_read_is_not_pressable():
    dev = _device(start_stop_entity=BUTTON)
    adapter = GenericAdapter(dev)
    dev.hass.states.set(BUTTON, "unknown")
    assert adapter.resume_pressable() is True
    dev.hass.states.broken.add(BUTTON)
    assert adapter.resume_pressable() is False


# ── ensure_enabled ─────────────────────────────────────────────────────────


async def test_no_start_stop_entity_sends_nothing():
    dev = _device()
    assert await GenericAdapter(dev).ensure_enabled() is False
    assert dev.sent == []


async def test_a_probe_that_raises_keeps_the_session_claim(caplog):
    dev = _device(start_stop_entity=SWITCH)

    def boom():
        raise RuntimeError("probe")
    dev.enable_entity_is_session_start = boom
    remembered = []

    def remember(flag):
        remembered.append(flag)
        raise RuntimeError("store")
    dev._remember_parked = remember
    with caplog.at_level(logging.DEBUG, logger=adapter_base.__name__):
        assert await GenericAdapter(dev).ensure_enabled() is True
    assert dev.sent == [("switch", "turn_on", {"entity_id": SWITCH})]
    assert dev._session_active is True
    assert remembered == [False]                   # the park was forgotten
    assert "enable_entity_is_session_start() failed: probe" in caplog.text
    assert "_remember_parked(False) failed: store" in caplog.text


# ── reports never raise ────────────────────────────────────────────────────


async def test_enable_blocked_report_survives_an_unreadable_switch(caplog):
    dev = _device(start_stop_entity=SWITCH)
    dev.hass.states.broken.add(SWITCH)
    dev._note_enable_blocked = MagicMock()
    with caplog.at_level(logging.DEBUG, logger=adapter_base.__name__):
        await GenericAdapter(dev).report_enable_blocked(now=1.0)
    dev._note_enable_blocked.assert_not_called()   # no evidence, no Repair
    assert "enable_state() failed in report" in caplog.text


async def test_enable_blocked_report_without_a_note_hook_does_nothing():
    dev = _device(start_stop_entity=SWITCH)
    dev.hass.states.set(SWITCH, "off")
    adapter = GenericAdapter(dev)
    assert adapter.enable_state() == (False, True)
    await adapter.report_enable_blocked(now=1.0)   # returns, nothing to call
    assert dev.sent == []


async def test_enable_blocked_report_files_the_switch_that_will_not_hold(caplog):
    dev = _device(start_stop_entity=SWITCH)
    dev.hass.states.set(SWITCH, "off")
    noted = []
    dev._note_enable_blocked = lambda now, error: noted.append((now, error)) or True
    await GenericAdapter(dev).report_enable_blocked(now=7.0)
    assert noted == [(7.0, repair_issues.ENABLE_WILL_NOT_HOLD)]

    def boom(now, error):
        raise RuntimeError("registry gone")
    dev._note_enable_blocked = boom
    with caplog.at_level(logging.DEBUG, logger=adapter_base.__name__):
        await GenericAdapter(dev).report_enable_blocked(now=8.0)
    assert "enable-blocked surface failed: registry gone" in caplog.text


async def test_failsafe_repair_that_cannot_be_filed_is_only_logged(caplog):
    adapter = GenericAdapter(_device())
    with patch.object(repair_issues, "raise_charger_failsafe_suspected",
                      side_effect=RuntimeError("no registry")), \
            patch.object(repair_issues, "clear_charger_failsafe_suspected",
                         side_effect=RuntimeError("no registry")), \
            caplog.at_level(logging.DEBUG, logger=adapter_base.__name__):
        await adapter.report_failsafe_suspected(60.0)
        await adapter.clear_failsafe_suspected()
    assert "failsafe repair not raised: no registry" in caplog.text
    assert "failsafe repair not cleared: no registry" in caplog.text


# ── amps and watts ─────────────────────────────────────────────────────────


def test_a_charger_without_an_id_converts_by_the_nameplate():
    coord = SimpleNamespace(_wpa_learner=WattsPerAmpLearner())
    dev = _device(charger_id="", _coordinator=coord)
    adapter = GenericAdapter(dev)
    assert adapter._wpa_context() is None
    assert adapter.amps_for_watts(4140.0) == 6


def test_a_phase_rule_that_raises_falls_back_to_the_adapters_phases():
    learner = WattsPerAmpLearner()

    def rule(_cid):
        raise RuntimeError("no belief yet")
    coord = SimpleNamespace(_wpa_learner=learner, _wpa_phases_for=rule)
    adapter = GenericAdapter(_device(_coordinator=coord))
    assert adapter._wpa_context() == (learner, "box", 3)


def test_zero_volts_converts_to_zero_amps():
    adapter = GenericAdapter(_device(voltage=0))
    assert adapter.amps_for_watts(4140.0) == 0


# ── wallbox: the pause switch ──────────────────────────────────────────────


def _registry(entries):
    reg = MagicMock()
    by_id = {e.entity_id: e for e in entries}
    reg.async_get = lambda eid: by_id.get(eid)
    reg.entities = by_id
    return reg


def _entry(entity_id, device_id):
    return SimpleNamespace(entity_id=entity_id, device_id=device_id,
                           platform="wallbox", translation_key=None,
                           original_name=None, name=None, unique_id=entity_id)


def _wallbox(**kw):
    kw.setdefault("current_entity_id", "number.wallbox_max_current")
    return _device(**kw)


def test_no_registry_means_no_pause_switch():
    adapter = WallboxAdapter(_wallbox())
    with patch.object(wallbox_mod.er, "async_get",
                      side_effect=RuntimeError("not loaded")):
        assert adapter._discover_pause_switch() is None


def test_the_pause_switch_is_found_on_the_chargers_own_device(caplog):
    reg = _registry([
        _entry("number.wallbox_max_current", "dev-1"),
        _entry("switch.other_pause_resume", "dev-2"),     # another charger
        _entry("sensor.wallbox_pause_count", "dev-1"),    # not a switch
        _entry("switch.wallbox_lock", "dev-1"),           # not the pause
        _entry("switch.wallbox_pause_resume", "dev-1"),
    ])
    adapter = WallboxAdapter(_wallbox())
    with patch.object(wallbox_mod.er, "async_get", return_value=reg) as lookup, \
            caplog.at_level(logging.INFO, logger=wallbox_mod.__name__):
        assert adapter._discover_pause_switch() == "switch.wallbox_pause_resume"
        assert adapter._discover_pause_switch() == "switch.wallbox_pause_resume"
    assert lookup.call_count == 1                         # cached
    assert "Wallbox pause switch discovered for Box" in caplog.text


def test_a_device_without_a_pause_switch_is_named_in_the_log(caplog):
    reg = _registry([_entry("number.wallbox_max_current", "dev-1"),
                     _entry("switch.wallbox_lock", "dev-1")])
    adapter = WallboxAdapter(_wallbox())
    with patch.object(wallbox_mod.er, "async_get", return_value=reg), \
            caplog.at_level(logging.WARNING, logger=wallbox_mod.__name__):
        assert adapter._discover_pause_switch() is None
    assert "no pause_resume switch discovered on device dev-1" in caplog.text


async def test_resume_sends_one_turn_on_to_the_found_switch():
    reg = _registry([_entry("number.wallbox_max_current", "dev-1"),
                     _entry("switch.wallbox_pause_resume", "dev-1")])
    dev = _wallbox()
    adapter = WallboxAdapter(dev)
    with patch.object(wallbox_mod.er, "async_get", return_value=reg):
        await adapter._toggle_pause_switch(turn_on=True)
    assert dev.sent == [
        ("switch", "turn_on", {"entity_id": "switch.wallbox_pause_resume"})]


async def test_a_device_that_lost_its_hass_sends_nothing():
    dev = _wallbox()
    adapter = WallboxAdapter(dev)
    adapter._pause_switch_entity = "switch.wallbox_pause_resume"
    adapter._pause_switch_searched = True
    dev.hass = None
    await adapter._toggle_pause_switch(turn_on=False)
    assert dev.sent == []
