"""#1479 — a yield whose signal has not been read since the start writes nothing.

@RienduPre: 2× Sessy, steered by Frank Energie "slim handelen", SEM set to
"yield" with Frank's binary sensor as the signal. On a restart the Frank
integration loaded about two minutes after SEM. In that gap the signal read
"unavailable", the book took "nothing known yet" for "nobody steers", and the
first cycle wrote to both Sessy setpoints. The write was only refused because
the Sessy entities were not loaded either.

Pinned here:

* the book: until the signal is read once, a yield holds; the first reading
  decides at once ("off" hands the device to SEM with no 5-minute hold, "on"
  yields as before); after a reading, a gap keeps what was known; observe and
  a device with no mode are not touched;
* the real setup on a real Home Assistant: with the signal still loading, the
  first refresh and the next cycles write nothing to the battery (no startup
  restore, no cycle write); once the signal reads "off" SEM writes; without
  the setting SEM writes from the start (the premise);
* a charger with a signal still loading is stamped as yielded;
* the coordinator says so in the log, and louder after five minutes;
* the setpoint message: an entity that cannot be read is not told to pick
  another entity; a wrong unit still is. The load stop says the same.
"""
from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.solar_energy_management.coordinator.external_control import (
    HOLD_S,
    MODE_OBSERVE,
    MODE_YIELD,
    ExternalControlBook,
    Spec,
)

NOW = datetime(2026, 12, 8, 21, 40, tzinfo=timezone.utc)
SIGNAL = "binary_sensor.energie_frank_energie_gebruiker_slim_handelen"


def _hass(**states):
    hass = MagicMock()
    hass.states.get = lambda eid: (
        SimpleNamespace(state=states[eid],
                        attributes={"friendly_name": "Slim handelen"})
        if eid in states else None)
    return hass


def _battery(mode=MODE_YIELD, entity=SIGNAL):
    return {"battery": Spec(mode, entity, "Slim handelen")}


# ── the book ─────────────────────────────────────────────────────────────

@pytest.mark.unit
class TestTheBook:
    @pytest.mark.parametrize("hass", [
        _hass(),                                   # not there yet
        _hass(**{SIGNAL: "unavailable"}),          # HA's restored placeholder
        _hass(**{SIGNAL: "unknown"}),
    ])
    def test_a_signal_still_loading_holds_the_yield(self, hass):
        book = ExternalControlBook()
        for t in (0.0, 10.0, 130.0, HOLD_S * 3):
            book.update(hass, _battery(), t, NOW)
            assert book.yielding("battery"), t
        row = book.rows()[0]
        assert row["yielding"] is True
        assert row["steered"] is False             # not known to be steered
        assert row["indicator_read"] is False
        assert book.line("battery", "Battery") == (
            "Battery: Slim handelen not read yet — SEM yielding")

    def test_the_first_off_hands_the_device_back_at_once(self):
        """It never read "on", so there is no flicker to ride out."""
        book = ExternalControlBook()
        book.update(_hass(), _battery(), 0.0, NOW)
        assert book.yielding("battery")
        book.update(_hass(**{SIGNAL: "off"}), _battery(), 130.0, NOW)
        assert not book.yielding("battery")
        assert book.waiting_s("battery", 130.0) is None
        assert book.rows()[0]["indicator_read"] is True

    def test_the_first_on_yields_from_then(self):
        book = ExternalControlBook()
        book.update(_hass(), _battery(), 0.0, NOW)
        book.update(_hass(**{SIGNAL: "on"}), _battery(), 133.0, NOW)
        assert book.yielding("battery")
        assert book.rows()[0]["steered"] is True
        assert "since 21:40 — SEM yielding" in book.line("battery", "Battery")

    def test_after_a_reading_a_gap_keeps_what_was_known(self):
        """#1079's gap rule stands once the signal has been read: a known
        "off" through a blink of "unavailable" stays SEM's."""
        book = ExternalControlBook()
        book.update(_hass(**{SIGNAL: "off"}), _battery(), 0.0, NOW)
        assert not book.yielding("battery")
        book.update(_hass(**{SIGNAL: "unavailable"}), _battery(), 10.0, NOW)
        assert not book.yielding("battery")
        book.update(_hass(), _battery(), 20.0, NOW)
        assert not book.yielding("battery")
        on = _hass(**{SIGNAL: "on"})
        book.update(on, _battery(), 30.0, NOW)
        book.update(_hass(**{SIGNAL: "unavailable"}), _battery(), 40.0, NOW)
        assert book.yielding("battery")

    def test_the_wait_is_measured_from_the_first_look(self):
        book = ExternalControlBook()
        book.update(_hass(), _battery(), 100.0, NOW)
        book.update(_hass(), _battery(), 400.0, NOW)
        assert book.waiting_s("battery", 400.0) == pytest.approx(300.0)

    def test_observe_is_not_held(self):
        book = ExternalControlBook()
        book.update(_hass(), _battery(MODE_OBSERVE), 0.0, NOW)
        assert not book.yielding("battery")
        assert book.waiting_s("battery", 0.0) is None

    def test_no_mode_is_not_held(self):
        book = ExternalControlBook()
        book.update(_hass(), {}, 0.0, NOW)
        assert not book.yielding("battery")
        assert book.waiting_s("battery", 0.0) is None

    def test_set_back_to_yield_waits_for_a_reading_again(self):
        book = ExternalControlBook()
        off = _hass(**{SIGNAL: "off"})
        book.update(off, _battery(), 0.0, NOW)
        book.update(off, {}, 1.0, NOW)              # set to none
        book.update(_hass(), _battery(), 2.0, NOW)  # back to yield, loading
        assert book.yielding("battery")


# ── the coordinator: the charger stamp and the log ───────────────────────

def _coord(config, hass):
    from custom_components.solar_energy_management.coordinator.coordinator import (
        SEMCoordinator,
    )
    c = MagicMock()
    c.config = config
    c.hass = hass
    c._external_control = ExternalControlBook()
    c._observer_mode = False
    c._ev_devices = {}
    c._charger_reconcilers = {}
    c._live_battery_adapters = lambda: []
    c._external_control_specs = lambda: SEMCoordinator._external_control_specs(c)
    return c, SEMCoordinator


@pytest.mark.unit
class TestTheCoordinator:
    def test_a_charger_with_its_signal_loading_is_stamped_yielded(self):
        c, C = _coord({"ev_chargers": [{
            "id": "zaptec", "external_control_mode": "yield",
            "external_control_indicator": "binary_sensor.grid_rewards"}]},
            _hass())
        dev = SimpleNamespace(external_yield=False)
        c._ev_devices = {"zaptec": dev}
        C._refresh_external_control(c)
        assert C.external_yielding(c, "charger:zaptec") is True
        assert dev.external_yield is True
        c.hass = _hass(**{"binary_sensor.grid_rewards": "off"})
        C._refresh_external_control(c)
        assert dev.external_yield is False

    def test_the_wait_is_said_then_said_louder(self, monkeypatch, caplog):
        from custom_components.solar_energy_management.coordinator import (
            coordinator as cmod,
        )
        from custom_components.solar_energy_management.utils.log_gate import (
            reset_log_gate,
        )
        reset_log_gate()
        clock = [1000.0]
        monkeypatch.setattr(cmod.time, "monotonic", lambda: clock[0])
        c, C = _coord({"battery_external_control_mode": "yield",
                       "battery_external_control_indicator": SIGNAL}, _hass())
        caplog.set_level(logging.INFO, logger=cmod._LOGGER.name)
        C._refresh_external_control(c)
        clock[0] += 10.0
        C._refresh_external_control(c)
        waits = [r for r in caplog.records if "#1479" in r.getMessage()]
        assert [r.levelno for r in waits] == [logging.INFO]
        assert SIGNAL in waits[0].getMessage()
        clock[0] += 300.0
        C._refresh_external_control(c)
        C._refresh_external_control(c)
        waits = [r for r in caplog.records if "#1479" in r.getMessage()]
        assert [r.levelno for r in waits] == [logging.INFO, logging.WARNING]
        assert "check the entity" in waits[1].getMessage()


# ── the real setup: the reporter's restart ───────────────────────────────

SETPOINT = "number.test_sessy_power_setpoint"
LIMIT = "number.test_battery_discharge_limit"


async def _start(hass, sem_config_entry, *, mode, signal_state):
    """The real setup with a Sessy-like battery: a power setpoint and a
    discharge limit, both readable (the worse case the reporter named: had
    the setpoint loaded, the write would have gone out). The limit holds a
    stale 0 W, so a startup restore would write."""
    from custom_components.solar_energy_management.tests.ha_plugin import (
        MockConfigEntry, async_mock_service,
    )
    from custom_components.solar_energy_management.const import DOMAIN
    from .test_services_real import _seed_sem_input_sensors, _setup_sem

    _seed_sem_input_sensors(hass)
    # No number platform until SEM's own loads, so a write before it would
    # raise; once it loads it replaces this service. Every call is counted
    # where Home Assistant announces it.
    async_mock_service(hass, "number", "set_value")
    calls = []
    hass.bus.async_listen(
        "call_service",
        lambda e: calls.append(SimpleNamespace(data=e.data["service_data"]))
        if (e.data.get("domain"), e.data.get("service"))
        == ("number", "set_value") else None)
    hass.states.async_set(SETPOINT, "150", {
        "unit_of_measurement": "W", "min": -2200, "max": 2200, "step": 1})
    hass.states.async_set(LIMIT, "0", {
        "unit_of_measurement": "W", "min": 0, "max": 5000, "step": 1})
    if signal_state is not None:
        hass.states.async_set(SIGNAL, signal_state)
    data = json.loads(json.dumps(dict(sem_config_entry.data)))
    data["observer_mode"] = False
    data["battery_force_discharge_control_entity"] = SETPOINT
    data["battery_discharge_control_entity"] = LIMIT
    data["battery_max_discharge_power"] = 5000
    if mode:
        data["battery_external_control_mode"] = mode
        data["battery_external_control_indicator"] = SIGNAL
    entry = MockConfigEntry(domain=DOMAIN, version=sem_config_entry.version,
                            minor_version=sem_config_entry.minor_version,
                            data=data, options={})
    await _setup_sem(hass, entry)
    coord = entry.runtime_data
    for _ in range(3):
        await coord.async_refresh()
        await hass.async_block_till_done()
    return entry, coord, calls


def _battery_writes(calls):
    out = []
    for call in calls:
        ent = call.data.get("entity_id")
        ents = ent if isinstance(ent, list) else [ent]
        out += [(e, call.data.get("value")) for e in ents
                if e in (SETPOINT, LIMIT)]
    return out


async def _unload(hass, entry):
    await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


@pytest.mark.asyncio
async def test_premise_without_the_setting_sem_writes_the_battery(
        sem_real_hass, sem_config_entry):
    entry, coord, writes = await _start(
        sem_real_hass, sem_config_entry, mode=None, signal_state=None)
    try:
        assert coord._observer_mode is False
        assert _battery_writes(writes), writes
    finally:
        await _unload(sem_real_hass, entry)


@pytest.mark.asyncio
async def test_a_signal_still_loading_gets_the_battery_no_write(
        sem_real_hass, sem_config_entry):
    """The reporter's restart. Before the fix the first cycle wrote."""
    entry, coord, writes = await _start(
        sem_real_hass, sem_config_entry, mode="yield", signal_state=None)
    try:
        assert coord.external_yielding("battery") is True
        assert _battery_writes(writes) == [], writes
        # HA's restored placeholder while the integration loads
        sem_real_hass.states.async_set(SIGNAL, "unavailable", {"restored": True})
        await coord.async_refresh()
        await sem_real_hass.async_block_till_done()
        assert _battery_writes(writes) == [], writes
        # Frank's integration loads: nobody steers now — SEM takes over
        sem_real_hass.states.async_set(SIGNAL, "off")
        await coord.async_refresh()
        await sem_real_hass.async_block_till_done()
        assert coord.external_yielding("battery") is False
        assert _battery_writes(writes), writes
    finally:
        await _unload(sem_real_hass, entry)


@pytest.mark.asyncio
async def test_a_signal_loading_then_on_never_gets_a_write(
        sem_real_hass, sem_config_entry):
    entry, coord, writes = await _start(
        sem_real_hass, sem_config_entry, mode="yield", signal_state=None)
    try:
        sem_real_hass.states.async_set(SIGNAL, "on")
        for _ in range(2):
            await coord.async_refresh()
            await sem_real_hass.async_block_till_done()
        assert coord.external_yielding("battery") is True
        assert _battery_writes(writes) == [], writes
    finally:
        await _unload(sem_real_hass, entry)


# ── the setpoint message ─────────────────────────────────────────────────

def _fd_adapter(state):
    from custom_components.solar_energy_management.coordinator.battery_adapters.generic import (
        GenericBatteryAdapter,
    )
    hass = MagicMock()
    hass.states.get = lambda eid: state if eid == SETPOINT else None
    hass.services.async_call = AsyncMock()
    return GenericBatteryAdapter(
        hass, {"battery_force_discharge_control_entity": SETPOINT})


@pytest.mark.unit
@pytest.mark.asyncio
class TestTheSetpointMessage:
    @pytest.mark.parametrize("state", [
        None, SimpleNamespace(state="unavailable", attributes={"restored": True}),
        SimpleNamespace(state="unknown", attributes={})])
    async def test_an_entity_not_read_yet_is_not_called_the_wrong_one(
            self, state, caplog):
        a = _fd_adapter(state)
        caplog.set_level(logging.INFO)
        assert await a._write_force_discharge(0.0) is False
        a._hass.services.async_call.assert_not_called()
        text = " ".join(r.getMessage() for r in caplog.records)
        assert "Pick a W/kW" not in text
        assert "cannot be read now" in text
        assert not any(r.levelno >= logging.WARNING for r in caplog.records
                       if SETPOINT in r.getMessage())
        assert a._fd_unit_refusals == 1           # #872 still counts it

    async def test_a_wrong_unit_still_says_pick_another(self, caplog):
        a = _fd_adapter(SimpleNamespace(
            state="10", attributes={"unit_of_measurement": "A"}))
        caplog.set_level(logging.INFO)
        assert await a._write_force_discharge(0.0) is False
        warn = [r.getMessage() for r in caplog.records
                if r.levelno == logging.WARNING and "REFUSED" in r.getMessage()]
        assert warn and "Pick a W/kW" in warn[0]

    async def test_a_dark_start_does_not_use_up_the_wrong_unit_line(self, caplog):
        """One line each: a start in the dark must not hide a wrong unit
        found later behind its own latch."""
        a = _fd_adapter(None)
        caplog.set_level(logging.INFO)
        await a._write_force_discharge(0.0)
        assert not any("Pick a W/kW" in r.getMessage() for r in caplog.records)
        a._hass.states.get = lambda eid: SimpleNamespace(
            state="10", attributes={"unit_of_measurement": "A"})
        await a._write_force_discharge(0.0)
        assert any("Pick a W/kW" in r.getMessage() for r in caplog.records)


@pytest.mark.unit
@pytest.mark.asyncio
class TestTheLoadStopMessage:
    async def _stop(self, state, caplog):
        from custom_components.solar_energy_management.devices.power_setpoint import (
            PowerSetpointDevice,
        )
        hass = MagicMock()
        hass.states.get = lambda eid: state
        hass.services.async_call = AsyncMock()
        dev = PowerSetpointDevice(hass, device_id="heater", name="Heater",
                                  rated_power=2000.0,
                                  entity_id="number.heater_power")
        caplog.set_level(logging.WARNING)
        await dev.deactivate()
        hass.services.async_call.assert_not_called()
        return " ".join(r.getMessage() for r in caplog.records
                        if "Not stopping" in r.getMessage())

    async def test_unreadable(self, caplog):
        text = await self._stop(None, caplog)
        assert "cannot be read now" in text
        assert "does not read as a power setpoint" not in text

    async def test_wrong_unit(self, caplog):
        text = await self._stop(SimpleNamespace(
            state="10", attributes={"unit_of_measurement": "A"}), caplog)
        assert "does not read as a power setpoint" in text


# ── review: the yield window at the start must not lose state ────────────

class _ExportAdapter:
    def __init__(self):
        self.limits: list = []
        self.releases = 0

    async def command_limit_export(self, watts):
        self.limits.append(watts)

    async def command_release_export(self):
        self.releases += 1


def _export_coord(hass):
    from custom_components.solar_energy_management.coordinator.coordinator import (
        SEMCoordinator,
    )
    from custom_components.solar_energy_management.coordinator.export_guard import (
        ExportGuard,
    )
    c = SEMCoordinator.__new__(SEMCoordinator)
    c._observer_mode = False
    c._surplus_controller = None
    c._export_guard = ExportGuard(engage_hold_s=120.0, release_hold_s=300.0)
    c._external_control = ExternalControlBook()
    c._external_control.update(hass, _battery(), 0.0, NOW)
    adapter = _ExportAdapter()
    c._export_control_adapter = lambda: adapter

    async def _persist(engaged):
        return None
    c._export_guard_persist = _persist
    return c, SEMCoordinator, adapter


async def _export_tick(c, C, t, verdict, export_w):
    cmd = c._export_guard.update(t, verdict, export_w)
    await C._apply_export_decision(
        c, SimpleNamespace(export_guard_enabled=True, export_command=cmd))


@pytest.mark.unit
@pytest.mark.asyncio
class TestTheExportCutAfterTheWindow:
    async def test_a_cut_held_back_while_the_signal_loads_is_sent_once_read_off(self):
        """Negative price at the restart: the guard engages at 120 s while
        the signal still loads, so the cut is held back. Before the fix the
        guard sat "engaged" over a cut it never made and sent nothing once
        the signal read "off"."""
        c, C, adapter = _export_coord(_hass())
        await _export_tick(c, C, 0.0, "closed", 800.0)
        await _export_tick(c, C, 125.0, "closed", 800.0)
        assert adapter.limits == []
        assert c._export_guard.state == "holding"
        assert c._export_guard._applied is False
        c._external_control.update(_hass(**{SIGNAL: "off"}), _battery(), 133.0, NOW)
        await _export_tick(c, C, 135.0, "closed", 800.0)
        assert adapter.limits == [0.0]
        assert c._export_guard.state == "engaged"

    async def test_a_release_held_back_is_sent_once_sem_steers_again(self):
        c, C, adapter = _export_coord(_hass(**{SIGNAL: "off"}))
        await _export_tick(c, C, 0.0, "closed", 800.0)
        await _export_tick(c, C, 125.0, "closed", 800.0)
        assert adapter.limits == [0.0]                 # SEM's own cut
        c._external_control.update(_hass(**{SIGNAL: "on"}), _battery(), 130.0, NOW)
        await _export_tick(c, C, 200.0, "open", 0.0)
        await _export_tick(c, C, 520.0, "open", 0.0)  # release due, held back
        assert adapter.releases == 0
        assert c._export_guard.state == "releasing"
        off = _hass(**{SIGNAL: "off"})
        c._external_control.update(off, _battery(), 530.0, NOW)
        c._external_control.update(off, _battery(), 530.0 + HOLD_S, NOW)
        await _export_tick(c, C, 540.0 + HOLD_S, "open", 0.0)
        assert adapter.releases == 1
        assert c._export_guard.state == "idle"

    async def test_no_yield_no_change(self):
        from custom_components.solar_energy_management.coordinator.export_guard import (
            ExportGuard,
        )
        g = ExportGuard(engage_hold_s=120.0, release_hold_s=300.0)
        g.update(0.0, "closed", 800.0)
        assert g.update(125.0, "closed", 800.0).intent is not None
        assert g.state == "engaged" and g._applied is True
        g.command_withheld()
        g.command_withheld()                           # once per write only
        assert g.state == "holding"
        assert g.update(130.0, "closed", 800.0).intent is not None


@pytest.mark.unit
class TestTheChargerTimersSurviveTheWindow:
    @staticmethod
    def _coord(hass):
        from custom_components.solar_energy_management.coordinator.coordinator import (
            SEMCoordinator,
        )
        c = MagicMock()
        c._observer_mode = False
        c._external_control = ExternalControlBook()
        c._external_control.update(hass, {"charger:zaptec": Spec(
            MODE_YIELD, "binary_sensor.grid_rewards", "")}, 0.0, NOW)
        c.external_yielding = lambda k: SEMCoordinator.external_yielding(c, k)
        c._yields_charger = lambda cid: SEMCoordinator._yields_charger(c, cid)
        c._charge_stability = MagicMock()
        return c, SEMCoordinator

    def test_an_unread_signal_keeps_the_restored_backoff(self):
        """The #610 backoff restored at the start must still be there if
        the signal then reads "off"."""
        from custom_components.solar_energy_management.coordinator import (
            reason_codes as RC,
        )
        from .test_1391_yield_without_signal import _charge
        c, C = self._coord(_hass())
        d = C._yield_or_stabilise(c, "zaptec", _charge(), None, None, 5.0)
        c._charge_stability.stand_aside.assert_not_called()
        c._charge_stability.filter.assert_not_called()
        assert d.reason_code == RC.CHARGER_YIELDED

    def test_a_known_yield_still_forgets_the_offers(self):
        from .test_1391_yield_without_signal import _charge
        c, C = self._coord(_hass(**{"binary_sensor.grid_rewards": "on"}))
        C._yield_or_stabilise(c, "zaptec", _charge(), None, None, 5.0)
        c._charge_stability.stand_aside.assert_called_once_with("zaptec")


@pytest.mark.unit
def test_a_real_stability_layer_keeps_the_facts_and_restarts_the_timers():
    """The real ``ChargeStability`` through the window: restored at the
    start with a #610 backoff, a give-up streak and a 40 s deficit. While
    the signal is unread the backoff and streak stay; the deficit timer
    starts again, so a late "off" does not read it as held all along."""
    from custom_components.solar_energy_management.coordinator.charge_stability import (
        ChargeStability,
    )
    from custom_components.solar_energy_management.coordinator.coordinator import (
        SEMCoordinator,
    )
    from .test_1391_yield_without_signal import _charge
    cs = ChargeStability()
    cs.restore_timers({"deficit": {"zaptec": 40.0}, "surplus": {"zaptec": 30.0},
                       "giveup_streak": {"zaptec": 2},
                       "giveup_backoff_remaining": {"zaptec": 2800.0}}, 1000.0)
    c = MagicMock()
    c._observer_mode = False
    c._external_control = ExternalControlBook()
    spec = {"charger:zaptec": Spec(MODE_YIELD, "binary_sensor.grid_rewards", "")}
    c._external_control.update(_hass(), spec, 1000.0, NOW)
    c.external_yielding = lambda k: SEMCoordinator.external_yielding(c, k)
    c._yields_charger = lambda cid: SEMCoordinator._yields_charger(c, cid)
    c._charge_stability = cs
    for t in (1000.0, 1060.0, 1130.0):
        SEMCoordinator._yield_or_stabilise(c, "zaptec", _charge(), None, None, t)
    snap = cs.snapshot_timers(1130.0)
    assert snap["giveup_streak"] == {"zaptec": 2}
    assert snap["giveup_backoff_remaining"]["zaptec"] == pytest.approx(2670.0)
    assert "zaptec" not in snap["deficit"]
    assert "zaptec" not in snap["surplus"]
    # a known yield forgets the offers, as #1391 does
    c._external_control.update(_hass(**{"binary_sensor.grid_rewards": "on"}),
                               spec, 1140.0, NOW)
    SEMCoordinator._yield_or_stabilise(c, "zaptec", _charge(), None, None, 1140.0)
    assert cs.snapshot_timers(1140.0)["giveup_streak"] == {}
