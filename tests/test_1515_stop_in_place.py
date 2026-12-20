"""#1515 — a stop that took is not sent again because a status says "charging".

@ViperRNMC's Tesla woke every 11–12 minutes while SEM had nothing to do. The
charger is a Tesla Wall Connector driven over Bluetooth (ESPHome Tesla BLE):
SEM stops it with the BLE "Charger" switch. The status sensor was the car's
own "Charging" flag from the Tesla cloud integration. Diagnostics (20.12):
the switch read off, the charger's power read 0.0 W, the flag read "on" — and
SEM had wanted the charger stopped for 12 cycles, "stop commanded while
drawing" 12. The reconciler took the flag as a draw and sent the stop again
every 60 s. A Bluetooth command wakes a sleeping car.

Now a charger whose stop control reads "stopped" (switch off, or the stop
select on SEM's stop option) and whose power shows no draw is not drawing,
whatever a status or the brand's flag says. A measured draw still is.

Round 2 (the open case on the issue, 20.12): with the power dark, a switch
that did not act still reads off, so the status says it draws again. Only
a "no draw" read after that stop, with neither the stop control nor the
status changed since, holds through the dark spell. The sleeping car reads
nothing, so that kept read is what lets it sleep.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock

import pytest

from custom_components.solar_energy_management.coordinator.charger_adapters.generic import (
    GenericAdapter,
)
from custom_components.solar_energy_management.coordinator.charger_reconciler import (
    STOP_REASSERT_DWELL_S,
    ActionKind,
    ChargerReconciler,
    DesiredState,
    ObservedState,
    charger_draws,
    observe,
)
from custom_components.solar_energy_management.coordinator.charger_types import (
    ChargerPower,
)

from .cycle_rig import CycleRig

LIMIT_A = 16
CID = "twc3"
SWITCH = "switch.tesla_model_3_charger"
NUMBER = "number.tesla_model_3_charging_current"
STATUS = "binary_sensor.model_3_charging"
POWER = "sensor.tesla_model_3_charge_power"
CABLE = "binary_sensor.tesla_model_3_charge_cable"

WIRED = {
    "solar_production_sensor": "sensor.solar",
    "grid_power_sensor": "sensor.grid",
    "battery_power_sensor": "sensor.batt",
    "battery_soc_sensor": "sensor.soc",
    "ev_power_sensor": POWER,
    "battery_capacity_kwh": 5.1,
    "battery_reserve_soc": 20,
}

GUARD = {
    "phase_guard_enabled": True, "phase_guard_enforcement_enabled": True,
    "phase_guard_topology": "grid_only", "phase_guard_phase_count": 3,
    "phase_guard_grid_limit_a": LIMIT_A,
    "phase_guard_grid_l1_current_entity": "sensor.l1",
    "phase_guard_grid_l2_current_entity": "sensor.l2",
    "phase_guard_grid_l3_current_entity": "sensor.l3",
}


def _charger(mode):
    return {"id": CID, "name": "TWC3", "ev_min_current": 6,
            "ev_max_current": 12, "ev_phases": 1, "ev_voltage": 230,
            "ev_current_control_entity": NUMBER,
            "ev_connected_sensor": CABLE,
            "ev_charging_sensor": STATUS,
            "ev_power_sensor": POWER,
            "ev_charging_power_sensor": POWER,
            "ev_start_stop_entity": SWITCH,
            "charge_mode": mode, "priority": 3,
            "ev_target_type": "kwh", "daily_ev_target": 10}


def _fresh(rig):
    """Every reading is fresh (the guard reads ``last_reported``), and
    ``last_changed`` moves only when the state does, as in HA."""
    from homeassistant.util import dt as dt_util
    store = rig.hass.states
    orig = store.get
    changed = {}

    def _get(entity_id, _orig=orig):
        st = _orig(entity_id)
        if st is not None:
            now = dt_util.utcnow()
            st.last_reported = now
            st.last_updated = now
            seen = changed.get(entity_id)
            if seen is None or seen[0] != st.state:
                seen = changed[entity_id] = (st.state, now)
            st.last_changed = seen[1]
        return st

    store.get = _get


def _rig(mode, *, guard=False):
    cfg = dict(WIRED)
    if guard:
        cfg.update(GUARD)
    rig = CycleRig(config=cfg, chargers=[_charger(mode)])
    dev = rig.coord._ev_devices[CID]
    dev.start_stop_entity = SWITCH
    dev.charging_status_entity = STATUS
    _fresh(rig)
    return rig


def _values(*, status="on", switch="off", power=0.0, current=6,
            cable="on", house_a=2.0):
    """The 20.12 diagnostics: no sun, the car plugged in, the switch off,
    0 W, and the car's cloud flag "on"."""
    l = {p: house_a for p in ("l1", "l2", "l3")}
    return {
        "sensor.solar": 0.0, "sensor.batt": 0.0, "sensor.soc": 40.0,
        "sensor.grid": -(sum(l.values()) * 230),
        POWER: power, STATUS: status, SWITCH: switch, NUMBER: current,
        CABLE: cable,
        "sensor.l1": (round(l["l1"], 1), {"unit_of_measurement": "A"}),
        "sensor.l2": (round(l["l2"], 1), {"unit_of_measurement": "A"}),
        "sensor.l3": (round(l["l3"], 1), {"unit_of_measurement": "A"}),
    }


#: the car asleep: Tesla BLE has no reading; the cloud flag keeps "on"
ASLEEP = {"power": "unknown", "current": "unknown"}

T0 = datetime(2026, 12, 20, 9, 0, tzinfo=timezone.utc).timestamp()


async def _cycles(rig, freezer, t, values, n):
    for _ in range(n):
        freezer.move_to(datetime.fromtimestamp(t, tz=timezone.utc))
        for eid, val in values.items():
            rig.hass.states.set(eid, val)
        await rig.coord._async_update_data()
        t += 10
    return t


def _to_car(rig, start=0):
    """Every write that reaches the car: the switch or the current number."""
    return [c for c in rig.calls[start:]
            if (c[2] or {}).get("entity_id") in (SWITCH, NUMBER)]


def _stops(rig, start=0):
    return [c for c in rig.calls[start:]
            if c[:2] == ("switch", "turn_off")
            and (c[2] or {}).get("entity_id") == SWITCH]


# ── The issue's case, through the real cycle ──────────────────────────


@pytest.mark.asyncio
async def test_sun_mode_sends_nothing_to_a_stopped_car_awake_or_asleep(freezer):
    """Sun mode, no sun. Awake 11 min (switch off, 0 W, flag "on"), then
    asleep 5 min (no BLE reading, flag still "on"), twice. Before: a stop
    every 60 s. Now: nothing reaches the car."""
    rig = _rig("solar_only")
    t = T0
    for _ in range(2):
        t = await _cycles(rig, freezer, t, _values(), 66)
        t = await _cycles(rig, freezer, t, _values(**ASLEEP), 30)
    assert _to_car(rig) == [], _to_car(rig)
    rec = rig.coord._charger_reconcilers[CID]
    assert rec._last_desired in ("IDLE", "OFF")
    assert rec._stop_commanded_while_drawing == 0


@pytest.mark.asyncio
async def test_the_guard_stop_is_not_sent_again_to_a_stopped_car(freezer):
    """The reporter's diagnostics: the phase guard wants the charger
    stopped every cycle (L2 over its limit here). The switch reads off and
    0 W: no stop goes out, awake or asleep."""
    rig = _rig("always_max", guard=True)
    t = await _cycles(rig, freezer, T0, _values(house_a=17.0), 66)
    t = await _cycles(rig, freezer, t, _values(house_a=17.0, **ASLEEP), 30)
    rec = rig.coord._charger_reconcilers[CID]
    assert rec._last_desired == "OFF"
    assert _stops(rig) == [], _stops(rig)
    assert rec._stop_commanded_while_drawing == 0


@pytest.mark.asyncio
async def test_a_box_that_draws_against_its_off_switch_is_still_stopped(freezer):
    """Control: switch off, flag "on" and 2 kW measured — the stop is not
    taking. It goes out again at the dwell, and the count runs."""
    rig = _rig("always_max", guard=True)
    await _cycles(rig, freezer, T0, _values(house_a=17.0, power=2000.0),
                  int(3 * STOP_REASSERT_DWELL_S / 10) + 1)
    assert len(_stops(rig)) >= 3, rig.calls
    rec = rig.coord._charger_reconcilers[CID]
    assert rec._stop_commanded_while_drawing > 0


@pytest.mark.asyncio
async def test_a_switch_that_reads_on_leaves_the_status_in_charge(freezer):
    """Control (#548): with the switch on, a "charging" status at 0 W is a
    box whose power lags. Sun mode with no sun stops it."""
    rig = _rig("solar_only")
    await _cycles(rig, freezer, T0, _values(switch="on"), 12)
    assert _stops(rig), rig.calls


@pytest.mark.asyncio
async def test_a_charger_stopped_by_0_a_alone_gets_no_repeat(freezer):
    """The same car with no switch saved: SEM stops it by writing 0 A. The
    number reads 0, 0 W, the flag "on": no write while the car is awake.
    (Asleep, number and power both read nothing, so the status decides
    again: left open in class 219.)"""
    rig = _rig("solar_only")
    rig.coord._ev_devices[CID].start_stop_entity = None
    await _cycles(rig, freezer, T0, _values(current=0), 66)
    assert _to_car(rig) == [], _to_car(rig)


# ── The open case of 20.12: the power dark ───────────────────────────


@pytest.mark.asyncio
async def test_the_guard_stop_goes_again_with_power_dark_since_the_stop(
        freezer):
    """The power has read nothing since the switch went off, the status
    says "charging". The switch may not have acted, so the phase guard's
    stop goes out again at the dwell."""
    rig = _rig("always_max", guard=True)
    await _cycles(rig, freezer, T0, _values(house_a=17.0, **ASLEEP),
                  int(3 * STOP_REASSERT_DWELL_S / 10) + 1)
    assert len(_stops(rig)) >= 2, rig.calls


@pytest.mark.asyncio
async def test_a_draw_against_the_off_switch_then_dark_is_still_stopped(
        freezer):
    """0 W read with the switch off (kept), then 2 kW measured against the
    off switch, then the power goes dark: the draw is what was seen last,
    so the stop keeps going out."""
    rig = _rig("always_max", guard=True)
    t = await _cycles(rig, freezer, T0, _values(house_a=17.0), 12)
    assert _stops(rig) == [], _stops(rig)
    assert rig.coord._charger_adapters[CID]._quiet_spell is not None
    t = await _cycles(rig, freezer, t, _values(house_a=17.0, power=2000.0),
                      12)
    start = len(rig.calls)
    await _cycles(rig, freezer, t, _values(house_a=17.0, **ASLEEP),
                  int(3 * STOP_REASSERT_DWELL_S / 10) + 1)
    assert len(_stops(rig, start)) >= 2, rig.calls[start:]


@pytest.mark.asyncio
async def test_a_status_that_turns_on_in_the_dark_gets_the_stop(freezer):
    """Awake: switch off, 0 W, status "off". Asleep, the status turns
    "charging": that is news the 0 W read cannot answer, so Sun mode with
    no sun sends the stop."""
    rig = _rig("solar_only")
    t = await _cycles(rig, freezer, T0, _values(status="off"), 12)
    assert _to_car(rig) == [], _to_car(rig)
    await _cycles(rig, freezer, t, _values(status="on", **ASLEEP),
                  int(2 * STOP_REASSERT_DWELL_S / 10) + 1)
    assert _stops(rig), rig.calls


@pytest.mark.asyncio
async def test_a_new_adapter_keeps_nothing(freezer):
    """The kept read lives on the adapter: a charger rebuilt (a reload)
    starts with nothing kept, so the status counts until power reads."""
    rig = _rig("solar_only")
    t = await _cycles(rig, freezer, T0, _values(), 12)
    rig.coord._charger_adapters.clear()
    start = len(rig.calls)
    t = await _cycles(rig, freezer, t, _values(**ASLEEP),
                      int(2 * STOP_REASSERT_DWELL_S / 10) + 1)
    assert _stops(rig, start), rig.calls[start:]
    # awake again: 0 W read, kept; asleep: nothing more reaches the car
    t = await _cycles(rig, freezer, t, _values(), 12)
    start = len(rig.calls)
    await _cycles(rig, freezer, t, _values(**ASLEEP), 30)
    assert _to_car(rig, start) == [], _to_car(rig, start)


# ── The night pass for a Sun-mode charger (review) ────────────────────


class _PoliceAdapter(GenericAdapter):
    """The real adapter's readings; its commands only counted."""

    def __init__(self, device):
        super().__init__(device)
        self.disables = 0

    async def command_disable(self):
        self.disables += 1

    async def command_current(self, amps, **kw):
        pass

    async def command_idle(self):
        pass

    async def command_max(self):
        pass


def _night_reading(*, dark):
    from types import SimpleNamespace
    return SimpleNamespace(
        ev_power=0.0,
        ev_power_per_charger={CID: 0.0},
        ev_power_per_charger_read={CID: not dark},
        ev_power_per_charger_raw={} if dark else {CID: 0.0},
        ev_connected_per_charger={CID: True},
        ev_charging_per_charger={CID: True},     # the cloud flag says so
        ev_connected=True, ev_charging=True,
    )


def test_the_night_pass_keeps_the_no_draw_read():
    """Another car charges at night, so the Tesla in Sun mode gets only the
    night pass (``_police_opted_out_charger``). It must pass this cycle's
    raw read too: else nothing is kept, and each sleep brings a stop that
    wakes the car."""
    import asyncio

    from custom_components.solar_energy_management.coordinator.ev_control import (
        EVControlMixin,
    )
    coord = EVControlMixin.__new__(EVControlMixin)
    coord.hass = MagicMock()
    coord.config = {}
    coord._charger_reconcilers = {}
    coord._observer_mode = False
    coord._surplus_controller = None
    dev = MagicMock()
    dev.hass = _hass({STATUS: "on", SWITCH: "off"})
    dev.start_stop_entity = SWITCH
    dev.charging_status_entity = STATUS
    dev.stop_select = lambda: None
    dev.current_entity_id = None
    dev._current_setpoint = 0
    adapter = _PoliceAdapter(dev)
    coord._charger_adapters = {CID: adapter}
    cfg = {"id": CID, "charge_mode": "solar_only",
           "ev_charging_sensor": STATUS}
    asyncio.run(coord._police_opted_out_charger(
        CID, dev, cfg, _night_reading(dark=False)))
    assert adapter._quiet_spell is not None
    for _ in range(12):
        asyncio.run(coord._police_opted_out_charger(
            CID, dev, cfg, _night_reading(dark=True)))
    assert adapter.disables == 0


# ── The adapter's reading ─────────────────────────────────────────────


class _Store:
    """States with a ``last_changed`` that moves only when the state does,
    as in HA. ``set`` changes a state one minute later than the last."""

    def __init__(self, states):
        self._t = datetime(2026, 12, 20, 9, 0, tzinfo=timezone.utc)
        self._m = {}
        for eid, val in states.items():
            self.set(eid, val)

    def set(self, eid, val):
        state, attrs = val if isinstance(val, tuple) else (val, {})
        old = self._m.get(eid)
        if old is not None and old.state == state:
            old.attributes = attrs
            return
        self._t += timedelta(minutes=1)
        st = MagicMock()
        st.state = state
        st.attributes = attrs
        st.last_changed = self._t
        self._m[eid] = st

    def get(self, eid):
        return self._m.get(eid)


def _hass(states):
    hass = MagicMock()
    hass.states = _Store(states)
    return hass


def _adapter(states, *, start_stop=SWITCH):
    dev = MagicMock()
    dev.hass = _hass(states)
    dev.start_stop_entity = start_stop
    dev.charging_status_entity = STATUS
    dev.stop_select = lambda: None
    return GenericAdapter(dev)


def _p(power_w=0.0, *, known=True, charging=False, raw=None):
    return ChargerPower(charger_id=CID, power_w=power_w, connected=True,
                        charging=charging, power_known=known,
                        power_raw_w=raw)


@pytest.mark.parametrize("switch,power,known,expected", [
    ("off", 0.0, True, False),     # the 20.12 diagnostics
    ("off", 0.0, False, True),     # dark power, no "no draw" kept: the
                                   # status counts (the switch may not act)
    ("off", 400.0, True, False),   # standby under the handshake floor
    ("off", 2000.0, True, True),   # a measured draw: the stop is not taking
    ("on", 0.0, True, True),       # #548: power lags a box that started
    ("unavailable", 0.0, True, True),  # no answer from the switch
])
def test_a_charging_status_against_the_stop_control(switch, power, known,
                                                    expected):
    a = _adapter({STATUS: "on", SWITCH: switch})
    assert a.actual_charging(_p(power, known=known)) is expected


def test_no_switch_keeps_the_status_in_charge():
    a = _adapter({STATUS: "on"}, start_stop=None)
    assert a.stop_in_place(_p()) is False
    assert a.actual_charging(_p()) is True


def test_a_status_that_says_stopped_still_says_so():
    a = _adapter({STATUS: "off", SWITCH: "on"})
    assert a.actual_charging(_p(5000.0)) is False


def test_the_stop_select_on_its_stop_option_is_in_place():
    """go-e and friends stop by a select: reading SEM's stop option is the
    same answer as a switch that reads off."""
    a = _adapter({STATUS: "on", "select.goe_mode": "off"}, start_stop=None)
    a._device.stop_select = lambda: ("select.goe_mode", "off")
    a.stop_reads_held = lambda: True
    assert a.stop_in_place(_p()) is True
    assert a.actual_charging(_p()) is False
    assert a.actual_charging(_p(3000.0)) is True
    a.stop_reads_held = lambda: False
    assert a.actual_charging(_p()) is True


@pytest.mark.parametrize("amps,power,expected", [
    ("0", 0.0, False),      # SEM's 0 A stop reads back, no draw
    ("0.0", 0.0, False),
    ("6", 0.0, True),       # a current set: the status decides (#548)
    ("unknown", 0.0, True),  # no reading of the number
    ("0", 3000.0, True),    # a measured draw beats the number
])
def test_the_current_number_on_0_a_is_in_place(amps, power, expected):
    a = _adapter({STATUS: "on", NUMBER: amps}, start_stop=None)
    a._device.current_entity_id = NUMBER
    assert a.actual_charging(_p(power)) is expected


def test_a_switch_that_reads_on_ends_the_check():
    """Review: a switch charger reads 0 A after SEM's stop (stop_session
    writes both). With the switch on again, the status decides (#548)."""
    a = _adapter({STATUS: "on", SWITCH: "on", NUMBER: "0"})
    a._device.current_entity_id = NUMBER
    assert a.stop_in_place(_p()) is False
    assert a.actual_charging(_p()) is True


@pytest.mark.parametrize("states", [
    {STATUS: "on", SWITCH: ("off", {"assumed_state": True})},
    {STATUS: "on", "input_boolean.wb_enable": "off"},
])
def test_a_reading_that_may_echo_sems_write_is_no_answer(states):
    """Review (the #976 rule): an optimistic switch or a helper may only
    show SEM's last write, so the status keeps the say."""
    ent = next(e for e in states if e != STATUS)
    a = _adapter(states, start_stop=ent)
    assert a.enable_state() == (False, True)
    assert a.stop_in_place(_p()) is False
    assert a.actual_charging(_p()) is True


def test_an_input_number_on_0_is_no_answer():
    a = _adapter({STATUS: "on", "input_number.wb_amps": "0"}, start_stop=None)
    a._device.current_entity_id = "input_number.wb_amps"
    assert a.stop_in_place(_p()) is False


def test_a_raw_read_over_the_floor_is_a_draw():
    """Review (#1425): a start shows in the raw read a cycle before the
    smoothed value; it counts as a draw."""
    a = _adapter({STATUS: "on", SWITCH: "off"})
    assert a.stop_in_place(_p(0.0, raw=1800.0)) is False
    assert a.actual_charging(_p(0.0, raw=1800.0)) is True
    assert a.stop_in_place(_p(0.0, raw=120.0)) is True


def test_a_switch_named_for_the_pause_reads_on_as_stopped(monkeypatch):
    """(#1042) V2C's "Pause session" is on while paused."""
    from custom_components.solar_energy_management.utils import switch_sense
    monkeypatch.setattr(switch_sense, "on_means_paused",
                        lambda hass, eid: eid == "switch.v2c_pause_session")
    a = _adapter({STATUS: "on", "switch.v2c_pause_session": "on"},
                 start_stop="switch.v2c_pause_session")
    assert a.enable_state() == (False, True)
    assert a.actual_charging(_p()) is False


# ── The "no draw" read kept for the dark spell ────────────────────────


def _kept(states=None):
    a = _adapter(states or {STATUS: "on", SWITCH: "off"})
    a.note_power_reading(_p(0.0, raw=0.0))
    return a


def test_a_no_draw_read_is_kept_for_the_dark_spell():
    a = _kept()
    assert a.stop_in_place(_p(0.0, known=False)) is True
    assert a.actual_charging(_p(0.0, known=False)) is False


def test_a_new_stop_needs_a_new_read():
    """The switch went on and off again: a new stop, not yet proved."""
    a = _kept()
    a._device.hass.states.set(SWITCH, "on")
    a._device.hass.states.set(SWITCH, "off")
    assert a.stop_in_place(_p(0.0, known=False)) is False
    assert a.actual_charging(_p(0.0, known=False)) is True


def test_a_status_that_changes_ends_the_kept_read():
    a = _kept()
    a._device.hass.states.set(STATUS, "off")
    a._device.hass.states.set(STATUS, "on")
    assert a.stop_in_place(_p(0.0, known=False)) is False


def test_a_measured_draw_forgets_the_kept_read():
    """A box that draws against its off switch: the draw is seen last."""
    a = _kept()
    a.note_power_reading(_p(2000.0, raw=2000.0))
    assert a.stop_in_place(_p(0.0, known=False)) is False
    a = _kept()
    a.note_power_reading(_p(0.0, raw=1800.0))       # (#1425) raw first
    assert a.stop_in_place(_p(0.0, known=False)) is False


def test_a_raw_draw_forgets_while_the_power_is_not_yet_a_reading():
    """Review: after dark reads the median stands on their 0 W, so the
    first live read is not yet a reading. Its raw 2 kW still forgets."""
    a = _kept()
    a.note_power_reading(_p(0.0, known=False, raw=2000.0))
    assert a.stop_in_place(_p(0.0, known=False)) is False


def test_a_dark_read_neither_keeps_nor_forgets():
    a = _kept()
    a.note_power_reading(_p(0.0, known=False))
    assert a.stop_in_place(_p(0.0, known=False)) is True
    b = _adapter({STATUS: "on", SWITCH: "off"})
    b.note_power_reading(_p(0.0, known=False))
    assert b.stop_in_place(_p(0.0, known=False)) is False


def test_a_read_without_its_raw_value_keeps_nothing():
    """A caller with no raw read of this cycle proves nothing new."""
    a = _adapter({STATUS: "on", SWITCH: "off"})
    a.note_power_reading(_p(0.0))
    assert a.stop_in_place(_p(0.0, known=False)) is False


def test_a_switch_that_reads_on_keeps_nothing():
    a = _adapter({STATUS: "on", SWITCH: "on"})
    a.note_power_reading(_p(0.0, raw=0.0))
    a._device.hass.states.set(SWITCH, "off")
    assert a.stop_in_place(_p(0.0, known=False)) is False


def test_a_state_with_no_change_time_keeps_nothing():
    a = _kept()
    a._device.hass.states.get(SWITCH).last_changed = None
    assert a.stop_in_place(_p(0.0, known=False)) is False


def test_the_select_and_the_number_keep_their_read_too():
    a = _adapter({STATUS: "on", "select.goe_mode": "off"}, start_stop=None)
    a._device.stop_select = lambda: ("select.goe_mode", "off")
    a.stop_reads_held = lambda: True
    assert a.stop_in_place(_p(0.0, known=False)) is False
    a.note_power_reading(_p(0.0, raw=0.0))
    assert a.stop_in_place(_p(0.0, known=False)) is True
    n = _adapter({STATUS: "on", NUMBER: "0"}, start_stop=None)
    n._device.current_entity_id = NUMBER
    assert n.stop_in_place(_p(0.0, known=False)) is False
    n.note_power_reading(_p(0.0, raw=0.0))
    assert n.stop_in_place(_p(0.0, known=False)) is True
    n._device.hass.states.set(NUMBER, "unknown")   # asleep: number dark
    assert n.stop_in_place(_p(0.0, known=False)) is False


# ── observe(): the brand's flag with a dark power read ────────────────


def test_the_flag_does_not_overrule_the_switch_when_power_is_dark():
    """The car asleep, no status answer: the brand flag (the same cloud
    sensor) says charging, the switch reads off, and 0 W was read after
    the stop. Not a draw, not blind."""
    a = _adapter({SWITCH: "off"})          # status sensor gone
    observe(a, _p(0.0, raw=0.0, charging=True))      # awake: 0 W read
    o = observe(a, _p(0.0, known=False, charging=True))
    assert o.charging is False
    assert o.blind is False
    assert charger_draws(a, _p(0.0, known=False, charging=True)) is False


def test_the_flag_counts_with_dark_power_and_nothing_kept():
    """The open case of 20.12: the power dark since the switch went off.
    The switch may not have acted, so the flag says it draws."""
    a = _adapter({SWITCH: "off"})
    o = observe(a, _p(0.0, known=False, charging=True))
    assert o.charging is True
    assert charger_draws(a, _p(0.0, known=False, charging=True)) is True


def test_the_flag_still_counts_while_the_switch_reads_on():
    a = _adapter({SWITCH: "on"})
    o = observe(a, _p(0.0, known=False, charging=True))
    assert o.charging is True


def test_a_number_on_0_with_dark_power_and_nothing_kept_is_a_draw():
    """With the power dark and no "no draw" read since the 0 A, the
    status says it draws: the stop goes out at the dwell."""
    a = _adapter({STATUS: "on", NUMBER: "0"}, start_stop=None)
    a._device.current_entity_id = NUMBER
    o = observe(a, _p(0.0, known=False))
    assert o.charging is True
    assert charger_draws(a, _p(0.0, known=False)) is True


def test_a_number_on_0_with_dark_power_stays_blind():
    """Review: with the power dark, a current number on 0 A is no answer
    on its own. With a "no draw" kept, the status that said "charging" is
    set aside, and the charger is blind like one whose status is silent:
    a demand stop goes out once per blind spell."""
    a = _adapter({STATUS: "on", NUMBER: "0"}, start_stop=None)
    a._device.current_entity_id = NUMBER
    observe(a, _p(0.0, raw=0.0))
    o = observe(a, _p(0.0, known=False))
    assert o.charging is False
    assert o.blind is True
    r = ChargerReconciler(charger_id=CID, heartbeat_s=30.0)
    kinds = [[x.kind for x in r.reconcile(DesiredState.OFF, 0, o,
                                          1000.0 + i * 70)]
             for i in range(10)]
    assert kinds.count([ActionKind.DISABLE]) == 1, kinds
    assert charger_draws(a, _p(0.0, known=False)) is None


def test_observe_reads_the_diagnostics_as_stopped():
    a = _adapter({STATUS: "on", SWITCH: "off"})
    o = observe(a, _p(0.0))
    assert o.charging is False
    r = ChargerReconciler(charger_id=CID, heartbeat_s=30.0)
    for i in range(20):
        assert [x.kind for x in r.reconcile(
            DesiredState.OFF, 0, o, 1000.0 + i * 70)] == [ActionKind.NONE]


# ── The blind row: a select on its stop option is an answer ───────────


def test_a_select_on_its_stop_option_is_not_blind():
    o = ObservedState(charging=False, setpoint_a=0, self_charging=False,
                      power_w=0.0, draw_known=False, stop_held=True)
    assert o.blind is False
    r = ChargerReconciler(charger_id=CID, heartbeat_s=30.0)
    assert [x.kind for x in r.reconcile(
        DesiredState.OFF, 0, o, 1000.0)] == [ActionKind.NONE]
    # the select on another option is no answer: one stop per blind spell
    o2 = ObservedState(charging=False, setpoint_a=0, self_charging=False,
                       power_w=0.0, draw_known=False, stop_held=False)
    assert o2.blind is True


# ── Guard: every reading built in SEM says what it knows ──────────────


def test_every_charger_reading_says_if_its_power_is_real_and_raw():
    """(#1422, #1425, #1515) A ``ChargerPower`` built without
    ``power_known`` reads a dark sensor as 0 W; one without
    ``power_raw_w`` keeps no "no draw" read and misses a start that shows
    in the raw read first (the night pass did both). Every one built
    outside the tests passes both."""
    import ast
    from pathlib import Path

    root = Path(__file__).resolve().parent.parent
    missing, found = [], []
    for path in root.rglob("*.py"):
        rel = path.relative_to(root)
        if rel.parts[0] in ("tests", "scripts", "tools") or "site-packages" in rel.parts:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if not (isinstance(node, ast.Call)
                    and getattr(node.func, "id", getattr(node.func, "attr", None))
                    == "ChargerPower"):
                continue
            found.append(str(rel))
            kws = {k.arg for k in node.keywords}
            if not {"power_known", "power_raw_w"} <= kws:
                missing.append(f"{rel}:{node.lineno}")
    # never vacuous: the main path and the night pass are in what it read
    assert "coordinator/build_view.py" in found, found
    assert "coordinator/ev_control.py" in found, found
    assert missing == [], missing

