"""(#1462 review) Each charger's session is read from ITS charger.

The session loop runs outside a PerChargerContext, so the host's
``_ev_device`` is always the first charger there. After the swap was
removed, the session's power read fell back to the host's pointer: charger
b's session started when a drew, and never when b charged alone. These run
the REAL coordinator's loop (``_track_charger_sessions``) with two real
charger devices and per-charger power sensors.
"""
from __future__ import annotations

from custom_components.solar_energy_management.coordinator.types import (
    PowerFlows,
    PowerReadings,
    SessionData,
)

from .cycle_rig import CycleRig

A, B = "wb_a", "wb_b"


def _charger(cid, prio):
    return {"id": cid, "name": cid, "priority": prio,
            "ev_power_sensor": f"sensor.{cid}_power",
            "ev_charging_power_sensor": f"sensor.{cid}_power",
            "ev_connected_sensor": f"binary_sensor.{cid}_plug",
            "ev_min_current": 6, "ev_max_current": 16}


def _rig():
    rig = CycleRig(config={"update_interval": 10},
                   chargers=[_charger(A, 1), _charger(B, 2)])
    rig.coord._ev_device = rig.coord._ev_devices[A]     # setup's primary
    return rig


def _cycle(rig, a_w, b_w, a_plug=True, b_plug=True):
    """One pass of the real session loop with these draws."""
    for cid, w in ((A, a_w), (B, b_w)):
        rig.hass.states.set(f"sensor.{cid}_power",
                            (str(w), {"unit_of_measurement": "W"}))
    p = PowerReadings()
    p.ev_power = float(a_w + b_w)
    p.ev_power_per_charger = {A: float(a_w), B: float(b_w)}
    p.ev_connected_per_charger = {A: a_plug, B: b_plug}
    p.ev_connected = a_plug or b_plug
    flows = PowerFlows(solar_to_ev=float(a_w + b_w))
    rig.coord._track_charger_sessions(p, flows)


def _active(rig, cid):
    sd = rig.coord._session_data_per_charger.get(cid)
    return bool(sd and sd.active)


def test_a_draws_b_idle_only_a_has_a_session():
    rig = _rig()
    for _ in range(3):
        _cycle(rig, 5000, 0)
    assert _active(rig, A)
    assert not _active(rig, B), "b's session must not start on a's draw"


def test_b_alone_starts_only_b():
    rig = _rig()
    for _ in range(3):
        _cycle(rig, 0, 4000)
    assert _active(rig, B), "b charging alone must start b's session"
    assert not _active(rig, A)


def test_both_charging_both_have_sessions():
    rig = _rig()
    for _ in range(3):
        _cycle(rig, 5000, 4000)
    assert _active(rig, A) and _active(rig, B)


def test_a_restart_mid_session_keeps_each_chargers_energy():
    """Each charger keeps its own restored session energy; a cycle of a
    alone adds nothing to b."""
    rig = _rig()
    rig.coord._session_data_per_charger[A] = SessionData(
        active=True, start_time="2026-12-03T08:00:00+00:00", energy_kwh=5.0)
    rig.coord._session_data_per_charger[B] = SessionData(
        active=True, start_time="2026-12-03T08:00:00+00:00", energy_kwh=2.0)
    rig.coord._last_ev_connected_per_charger.update({A: True, B: True})
    _cycle(rig, 5000, 0)
    assert rig.coord._session_data_per_charger[A].energy_kwh >= 5.0
    assert rig.coord._session_data_per_charger[B].energy_kwh == 2.0
    assert (rig.coord._session_data_per_charger[A]
            is not rig.coord._session_data_per_charger[B])


def test_the_loop_leaves_the_host_and_power_flags_alone():
    """No swap: the host's pointer and the shared plug flag are what they
    were before the loop."""
    rig = _rig()
    p = PowerReadings()
    p.ev_power_per_charger = {A: 0.0, B: 4000.0}
    p.ev_connected_per_charger = {A: False, B: True}
    p.ev_connected = True
    before = rig.coord._ev_device
    rig.coord._track_charger_sessions(p, PowerFlows())
    assert rig.coord._ev_device is before
    assert p.ev_connected is True
