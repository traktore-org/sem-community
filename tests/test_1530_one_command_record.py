"""#1530 — one record of a command and its reason, for every surface.

The decision log row, the watch-only row (``would_decisions``), the two bus
events and the log line of a command all come from one call
(``decision_log.note_command``), so they cannot name different reasons.

Part 1 drives every sending seam — charger, battery, export limit, load,
peak shed — through a fixed script, live and watch-only, and compares all
four surfaces with ``fixtures/1530_command_record.json``. That file was
written by the code as it was BEFORE the merge (``feature/1521-plan``,
4b636282): same keys, same texts, same order, same cut lengths.

Part 2 pins the one call itself.
"""
from __future__ import annotations

import copy
import json
import logging
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from custom_components.solar_energy_management.coordinator import (
    surplus_controller as sc_mod,
)
from custom_components.solar_energy_management.coordinator.actuate import actuate
from custom_components.solar_energy_management.coordinator.actuate_battery import (
    actuate_battery,
)
from custom_components.solar_energy_management.coordinator.actuate_export import (
    actuate_export,
)
from custom_components.solar_energy_management.coordinator.charger_reconciler import (
    ChargerReconciler,
)
from custom_components.solar_energy_management.coordinator.charger_types import (
    BatteryDecision,
    BatteryIntent,
    ChargerDecision,
    ChargerIntent,
    ChargerPower,
    ExportDecision,
    ExportIntent,
)
from custom_components.solar_energy_management.coordinator.decision_log import (
    KIND_LOAD,
    DecisionLog,
    note_command,
)
from custom_components.solar_energy_management.coordinator.surplus_controller import (
    LoadIntent,
    SurplusController,
)
from custom_components.solar_energy_management.devices.base import (
    ControllableDevice,
    DeviceControlMode,
)
from custom_components.solar_energy_management.utils.log_gate import reset_log_gate

FIXTURE = Path(__file__).parent / "fixtures" / "1530_command_record.json"
PKG = "custom_components.solar_energy_management"
CHARGER = "box_a"
LONG = "a reason far longer than the log keeps " * 6     # 234 characters


@pytest.fixture(autouse=True)
def _gate():
    reset_log_gate()
    yield
    reset_log_gate()


# ───────────────────────── the recorder ─────────────────────────


class _Tape:
    """Everything a reader can see after one step."""

    def __init__(self, caplog):
        self.caplog = caplog
        self.steps: list = []
        self._seen_events = 0
        self._seen_rows = 0
        self._seen_logs = 0

    def step(self, seam: str, label: str, sc, calls=None) -> None:
        fired = sc.hass.bus.async_fire.call_args_list
        events = []
        for call in fired[self._seen_events:]:
            payload = dict(call.args[1])
            payload.pop("time", None)
            events.append([call.args[0], payload])
        self._seen_events = len(fired)
        rows = []
        for row in sc.decision_log.records()[self._seen_rows:]:
            row = dict(row)
            row.pop("time", None)
            rows.append(row)
        self._seen_rows = len(sc.decision_log.records())
        logs = [[r.name.replace(PKG + ".", ""), r.levelname, r.getMessage()]
                for r in self.caplog.records[self._seen_logs:]
                if r.name.startswith(PKG) and r.levelno >= logging.INFO]
        self._seen_logs = len(self.caplog.records)
        self.steps.append({
            "seam": seam, "step": label,
            "rows": rows,
            "would": copy.deepcopy(dict(sc.observer_decisions)),
            "events": events,
            "logs": logs,
            "calls": list(calls or []),
        })

    def new_controller(self):
        sc = SurplusController(MagicMock())
        sc.hass.bus.async_fire = MagicMock()
        self._seen_events = 0
        self._seen_rows = 0
        return sc


def _calls(mock, names) -> list:
    out = []
    for name in names:
        m = getattr(mock, name)
        for c in m.await_args_list:
            out.append([name, [repr(a) for a in c.args]])
        m.reset_mock()
    return out


# ───────────────────────── the charger ─────────────────────────


def _cdec(intent=ChargerIntent.CHARGE_AT_AMPS, amps=10, mode="solar_only",
          reason="surplus 4200 W", **kw):
    return ChargerDecision(charger_id=CHARGER, mode=mode, intent=intent,
                           commanded_amps=amps, reason=reason, **kw)


_CHARGER_VERBS = ("command_current", "command_disable", "command_park_off",
                  "arm_failsafe", "ensure_enabled")


def _charger_adapter():
    dev = MagicMock()
    dev._current_setpoint = 0
    dev.name = "Garage box"
    dev.observer_mode = False
    dev.contactor_surface = False
    dev.can_stop_charging = MagicMock(return_value=True)
    a = MagicMock()
    a._device = dev
    a.phases, a.voltage, a.max_current_a = 3, 230.0, 32
    a.actual_charging = MagicMock(return_value=True)
    a.is_self_charging = MagicMock(return_value=False)
    a.enable_state = MagicMock(return_value=(None, True))

    async def _write(amps):
        dev._current_setpoint = amps
    a.command_current = AsyncMock(side_effect=_write)
    for m in _CHARGER_VERBS[1:]:
        setattr(a, m, AsyncMock())
    return a


_POWER = ChargerPower(charger_id=CHARGER, power_w=6900.0, connected=True,
                      charging=True)

_CHARGER_SCRIPT = [
    ("charge 10", False, _cdec(amps=10)),
    ("charge 10 again", False, _cdec(amps=10)),
    ("charge 11", False, _cdec(amps=11, reason="surplus 4900 W")),
    ("a coded reason", False, _cdec(amps=13, reason="cheap hour",
                                    reason_code="charger_cheap_hour",
                                    reason_params={"price": 0.1234})),
    ("a long reason", False, _cdec(amps=16, mode="always_max", reason=LONG)),
    ("idle 1", False, _cdec(intent=ChargerIntent.IDLE, amps=0, reason="no surplus")),
    ("idle 2", False, _cdec(intent=ChargerIntent.IDLE, amps=0, reason="no surplus")),
    ("idle 3", False, _cdec(intent=ChargerIntent.IDLE, amps=0, reason="no surplus")),
    ("idle 4", False, _cdec(intent=ChargerIntent.IDLE, amps=0, reason="no surplus")),
    ("idle 5", False, _cdec(intent=ChargerIntent.IDLE, amps=0, reason="no surplus")),
    ("watch: charge 8", True, _cdec(amps=8, reason="surplus 3100 W")),
    ("watch: charge 8 again", True, _cdec(amps=8, reason="surplus 3150 W")),
    ("watch: a long reason", True, _cdec(amps=9, reason=LONG)),
    ("watch: idle", True, _cdec(intent=ChargerIntent.IDLE, amps=0,
                                reason="no surplus")),
    ("live again: charge 8", False, _cdec(amps=8, reason="surplus 3100 W")),
]


async def _run_charger(tape: _Tape) -> None:
    sc = tape.new_controller()
    ad = _charger_adapter()
    rec = ChargerReconciler(charger_id=CHARGER, heartbeat_s=3600.0)
    for label, observer, decision in _CHARGER_SCRIPT:
        ad._device.observer_mode = observer
        await actuate(decision, ad, _POWER, rec, observer=observer, controller=sc)
        sc.retire_unpublished_observer_decisions()
        tape.step("charger", label, sc, _calls(ad, _CHARGER_VERBS))


# ───────────────────────── the battery ─────────────────────────

_BATTERY_VERBS = ("command_off", "command_normal", "command_limit_discharge",
                  "command_force_charge", "command_stop_force_charge",
                  "command_force_discharge", "command_stop_force_discharge")


def _battery_adapter():
    a = MagicMock()
    a.supports_forced_charge = True
    a.supports_forced_discharge = True
    a.last_intent = None
    a.last_discharge_limit_w = -1.0
    a._capped_charge_w = None
    a._room_stopped = False
    for m in _BATTERY_VERBS:
        setattr(a, m, AsyncMock(return_value=True))
    return a


def _bdec(intent, reason="cheap night", **kw):
    return BatteryDecision(battery_id="b1", intent=intent, reason=reason, **kw)


_FC = dict(target_soc=80.0, charge_power_w=3000.0, duration_min=60)

_BATTERY_SCRIPT = [
    ("force charge", False, _bdec(BatteryIntent.FORCE_CHARGE, **_FC)),
    ("force charge again", False, _bdec(BatteryIntent.FORCE_CHARGE, **_FC)),
    ("stop force charge", False, _bdec(BatteryIntent.STOP_FORCE_CHARGE,
                                       reason="window over")),
    ("limit 900", False, _bdec(BatteryIntent.LIMIT_DISCHARGE,
                               reason="car charges", discharge_limit_w=900.0)),
    ("limit 950", False, _bdec(BatteryIntent.LIMIT_DISCHARGE,
                               reason="car charges", discharge_limit_w=950.0)),
    ("limit, coded", False, _bdec(BatteryIntent.LIMIT_DISCHARGE, reason=LONG,
                                  reason_code="battery_keep_for_peak",
                                  discharge_limit_w=2400.0)),
    ("normal", False, _bdec(BatteryIntent.NORMAL, reason="nothing to do")),
    ("watch: limit 900", True, _bdec(BatteryIntent.LIMIT_DISCHARGE,
                                     reason="car charges", discharge_limit_w=900.0)),
    ("watch: limit 900 again", True, _bdec(BatteryIntent.LIMIT_DISCHARGE,
                                           reason="car charges",
                                           discharge_limit_w=900.0)),
    ("watch: force charge", True, _bdec(BatteryIntent.FORCE_CHARGE, reason=LONG,
                                        reason_code="battery_cheap_charge", **_FC)),
    ("watch: stop", True, _bdec(BatteryIntent.STOP_FORCE_CHARGE,
                                reason="window over")),
    ("watch: normal", True, _bdec(BatteryIntent.NORMAL, reason="nothing to do")),
    ("live again: normal", False, _bdec(BatteryIntent.NORMAL,
                                        reason="nothing to do")),
]


async def _run_battery(tape: _Tape) -> None:
    sc = tape.new_controller()
    ad = _battery_adapter()
    for label, observer, decision in _BATTERY_SCRIPT:
        await actuate_battery(decision, ad, observer=observer, controller=sc)
        sc.retire_unpublished_observer_decisions()
        tape.step("battery", label, sc, _calls(ad, _BATTERY_VERBS))


# ───────────────────────── the export limit ─────────────────────────

_EXPORT_VERBS = ("command_limit_export", "command_release_export")

_EXPORT_SCRIPT = [
    ("limit 0", False, None, ExportDecision(ExportIntent.LIMIT, 0.0, "price below zero")),
    ("nothing", False, "engaged", ExportDecision(reason="holding")),
    ("limit 1500", False, None, ExportDecision(ExportIntent.LIMIT, 1500.0, LONG)),
    ("release", False, None, ExportDecision(ExportIntent.RELEASE, 0.0, "price back")),
    ("watch: limit 0", True, None,
     ExportDecision(ExportIntent.LIMIT, 0.0, "price below zero")),
    ("watch: standing", True, "engaged", ExportDecision(reason="holding")),
    ("watch: release", True, None, ExportDecision(ExportIntent.RELEASE, 0.0, LONG)),
    ("watch: nothing", True, None, ExportDecision(reason="holding")),
]


async def _run_export(tape: _Tape) -> None:
    sc = tape.new_controller()
    ad = MagicMock()
    ad.command_limit_export = AsyncMock()
    ad.command_release_export = AsyncMock()
    ad._last_error = None
    ad.dry_run_export = MagicMock(return_value={
        "service": "number.set_value", "data": {"value": 0}})
    for label, observer, standing, decision in _EXPORT_SCRIPT:
        withheld: list = []
        out = await actuate_export(decision, ad, observer=observer, controller=sc,
                                   standing=standing, withheld=withheld)
        sc.retire_unpublished_observer_decisions()
        calls = _calls(ad, _EXPORT_VERBS)
        calls.append(["returned", [repr(out)]])
        calls.append(["withheld rows", [str(len(withheld))]
                      + [str(r.get("standing")) for r in withheld]])
        tape.step("export", label, sc, calls)


# ───────────────────────── the loads ─────────────────────────


class _Load:
    def __init__(self):
        self.device_id = "towel"
        self.name = "Towel heater"
        self.priority = 5
        self.rated_power = 600.0
        self.control_mode = DeviceControlMode.SURPLUS
        self._active = False
        self._sem_owned = False
        self._sem_commanded = False
        self._observed_off_since = None
        self._last_activated = None
        self._last_deactivated = None
        self.is_stepped_down = False

    @property
    def is_active(self):
        return self._active

    def get_current_consumption(self):
        return self.rated_power if self._active else 0.0

    def can_activate(self):
        return True

    def can_deactivate(self):
        return True

    async def activate(self, watts):
        self._active = True
        return self.rated_power

    async def deactivate(self):
        self._active = False

    async def adjust_power(self, watts):
        return self.get_current_consumption()

    record_activated = ControllableDevice.record_activated
    record_deactivated = ControllableDevice.record_deactivated


_LOAD_WATCH_SCRIPT = [
    ("watch: idle", False, LoadIntent(False, 0.0, None, "no source")),
    ("watch: start", False, LoadIntent(True, 800.0, "solar", "surplus 900 W")),
    ("watch: start again", False, LoadIntent(True, 800.0, "solar", "surplus 950 W")),
    ("watch: coded start", False,
     LoadIntent(True, 800.0, "cheap_grid", LONG, code="load_cheap_hour")),
    ("watch: adjust", True, LoadIntent(True, 700.0, "solar", "surplus 700 W")),
    ("watch: stop", True, LoadIntent(False, 0.0, None, "not enough sun",
                                     code="load_surplus_short")),
    ("watch: step down", False,
     LoadIntent(False, 0.0, None, "grid asks for less",
                code="load_step_down", step_down=True)),
]


async def _run_loads(tape: _Tape) -> None:
    sc = tape.new_controller()
    dev = _Load()
    dev._controller = sc
    await sc_mod._activate_owned(dev, 600.0, reason_code="surplus",
                                 text="enough sun to start")
    tape.step("load", "start", sc)
    await sc_mod._adjust_owned(dev, 650.0)
    tape.step("load", "adjust", sc)
    await sc_mod._deactivate_owned(dev, reason_code="surplus_short", text=LONG)
    tape.step("load", "stop", sc)
    for label, active, intent in _LOAD_WATCH_SCRIPT:
        dev._active = active
        sc_mod._reconcile_load_observe(dev, intent, active, controller=sc)
        sc.retire_unpublished_observer_decisions()
        tape.step("load", label, sc)
    dev._active, dev.is_stepped_down = False, True
    sc_mod._reconcile_load_observe(
        dev, LoadIntent(False, 0.0, None, "no source"), False, controller=sc)
    sc.retire_unpublished_observer_decisions()
    tape.step("load", "watch: step-down released", sc)


# ───────────────────────── the peak shed ─────────────────────────


def _load_manager(mock_hass, sc):
    from custom_components.solar_energy_management.load_management import (
        LoadManagementCoordinator,
    )
    entry = MagicMock()
    entry.options = {"load_management_enabled": True, "target_peak_limit": 5.0}
    entry.entry_id = "e1530"
    base = f"{PKG}.features.load_management."
    with patch(base + "LoadDeviceDiscovery"), patch(base + "Store") as store:
        store.return_value = MagicMock(
            async_load=AsyncMock(return_value=None), async_save=AsyncMock())
        lm = LoadManagementCoordinator(mock_hass, entry)
    lm._observer_mode = False
    lm.hass.services.async_call = AsyncMock()
    lm.hass.states.get = MagicMock(return_value=SimpleNamespace(
        state="on", attributes={}))
    lm._devices["boiler"] = {
        "friendly_name": "Boiler", "power_entity": "sensor.boiler_power",
        "power_rating": 2000.0, "is_available": True, "priority": 5,
        "is_critical": False, "is_controllable": True,
        "device_type": "individual_device", "control_mode": "peak_only",
        "surplus_managed": False,
        "control": {"type": "switch", "entity": "switch.boiler"},
    }
    lm.decision_log = sc.decision_log
    return lm


async def _run_shed(tape: _Tape, mock_hass) -> None:
    sc = tape.new_controller()
    lm = _load_manager(mock_hass, sc)
    await lm._shed_device("boiler", "EMERGENCY")
    tape.step("shed", "shed", sc)
    lm._can_restore_device = MagicMock(return_value=True)
    await lm._restore_device("boiler")
    tape.step("shed", "restore", sc)
    await lm._shed_device("boiler", "PHASE")
    tape.step("shed", "phase shed", sc)
    lm._log_shed("boiler", "EMERGENCY", shed=False, observer=True)
    tape.step("shed", "watch: restore", sc)
    lm._log_shed("boiler", "EMERGENCY", shed=True, observer=True)
    tape.step("shed", "watch: shed", sc)


async def _record(caplog, mock_hass) -> list:
    caplog.set_level(logging.INFO, logger=PKG)
    tape = _Tape(caplog)
    await _run_charger(tape)
    await _run_battery(tape)
    await _run_export(tape)
    await _run_loads(tape)
    await _run_shed(tape, mock_hass)
    return json.loads(json.dumps(tape.steps, default=str))


async def test_every_surface_reads_as_before(caplog, mock_hass):
    """Rows, watch-only rows, events, log lines and the calls that left —
    step by step, as the code before the merge wrote them."""
    steps = await _record(caplog, mock_hass)
    if os.environ.get("SEM_1530_WRITE_FIXTURE"):
        FIXTURE.write_text(json.dumps(steps, indent=1, sort_keys=True) + "\n")
    want = json.loads(FIXTURE.read_text())
    assert len(steps) == len(want)
    for got, exp in zip(steps, want, strict=True):
        assert got == exp, f"{exp['seam']} · {exp['step']}"


def test_the_fixture_covers_every_seam_and_both_ways():
    want = json.loads(FIXTURE.read_text())
    seams = {s["seam"] for s in want}
    assert seams == {"charger", "battery", "export", "load", "shed"}
    for seam in seams:
        rows = [r for s in want if s["seam"] == seam for r in s["rows"]]
        assert any(r["observer"] for r in rows), seam
        assert any(not r["observer"] for r in rows), seam
    assert any(s["would"] for s in want)
    assert any(len(r["text"]) == 120 for s in want for r in s["rows"])
    assert any(len(w["reason"]) > 120 for s in want for w in s["would"].values())


# ───────────────────────── part 2: the one call ─────────────────────────

def _sc():
    sc = SurplusController(MagicMock())
    sc.hass.bus.async_fire = MagicMock()
    return sc


class TestTheOneCall:

    def test_one_text_reaches_both_surfaces(self):
        sc = _sc()
        rec = note_command(
            sc, kind=KIND_LOAD, device_id="towel", verb="on", text=LONG,
            reason_code="load_cheap_hour", observer=True, name="Towel heater",
            quiet_first_rest=False,
            would={"key": "towel", "name": "Towel heater", "action": "activate",
                   "power_w": 600.0, "kind": "load"})
        assert rec is not None and rec.text == LONG[:120]
        assert sc.observer_decisions["towel"]["reason"] == LONG
        assert sc.decision_log.last(KIND_LOAD, "towel")["text"] == LONG[:120]

    def test_a_command_in_force_writes_no_row(self):
        sc = _sc()
        assert note_command(
            sc, kind=KIND_LOAD, device_id="towel", verb="on", text="held",
            observer=True, sends=False,
            would={"key": "towel", "name": "Towel", "action": "hold",
                   "kind": "load"}) is None
        assert len(sc.decision_log) == 0
        assert sc.observer_decisions["towel"]["action"] == "hold"

    def test_a_broken_roster_never_costs_the_row(self):
        sc = _sc()
        sc.publish_observer_decision = MagicMock(side_effect=RuntimeError("gone"))
        rec = note_command(
            sc, kind=KIND_LOAD, device_id="towel", verb="on", text="sun",
            quiet_first_rest=False, would={"key": "towel"})
        assert rec is not None and rec.new == "on"

    def test_no_log_and_no_controller_is_quiet(self):
        assert note_command(kind=KIND_LOAD, device_id="x", verb="on") is None
        assert note_command(MagicMock(), kind=KIND_LOAD, device_id="x",
                            verb="on", would={"key": "x"}) is None

    def test_a_seam_may_hold_the_log_itself(self):
        log = DecisionLog(MagicMock())
        rec = note_command(log=log, kind=KIND_LOAD, device_id="boiler",
                           verb="off", text="peak", quiet_first_rest=False)
        assert rec is not None and len(log) == 1


def test_no_seam_writes_a_surface_past_the_one_call():
    """The log's ``record`` and the roster's ``publish_observer_decision``
    are called from ``decision_log.note_command`` and nowhere else."""
    import ast
    root = Path(__file__).parent.parent
    found = []
    for path in sorted(root.rglob("*.py")):
        rel = path.relative_to(root).as_posix()
        if rel.startswith(("tests/", "tools/", "graphify-out/", "scripts/")):
            continue
        for node in ast.walk(ast.parse(path.read_text())):
            if (isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Attribute)
                    and node.func.attr in ("publish_observer_decision", "record")
                    and (node.func.attr != "record"
                         or "log" in ast.unparse(node.func.value).lower())):
                found.append(f"{rel}:{node.func.attr}")
    assert sorted(found) == [
        "coordinator/decision_log.py:publish_observer_decision",
        "coordinator/decision_log.py:record"]
