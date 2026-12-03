"""(#1460) Five writes got past a gate that should stop them.

An architecture review traced every path that can change a device and found
five that skipped a gate the rest of SEM keeps. Each test below builds the
real objects the production path uses (no field a real class lacks), shows
the write, and pins the gate.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from types import MethodType, SimpleNamespace
from unittest.mock import MagicMock

from custom_components.solar_energy_management.coordinator.coordinator import (
    SEMCoordinator,
)
from custom_components.solar_energy_management.coordinator.ev_control import (
    EVControlMixin,
)
from custom_components.solar_energy_management.coordinator.external_control import (
    MODE_YIELD,
    ExternalControlBook,
    Spec,
)


# -- H1: the night-gate police pass keeps the yield ---------------------------

class _RecordingAdapter:
    """The hardware boundary: real reconciler above, recorder below."""

    def __init__(self, device):
        self._device = device
        self.disables = 0
        self.currents: list[int] = []

    def actual_charging(self, power) -> bool:
        return float(getattr(power, "power_w", 0.0) or 0.0) > 500

    def is_self_charging(self, power) -> bool:
        return False

    async def command_disable(self):
        self.disables += 1

    async def command_current(self, amps):
        self.currents.append(amps)


def _yielding_book(cid: str) -> ExternalControlBook:
    """A real book: the user set "SEM yields" for this charger with no
    signal, so it is steered all the time (#1391)."""
    book = ExternalControlBook()
    book.update(MagicMock(), {f"charger:{cid}": Spec(mode=MODE_YIELD)},
                now_mono=1000.0, now_wall=datetime.now(timezone.utc))
    assert book.yielding(f"charger:{cid}")
    return book


def _police_coord(cid: str, draw_w: float, *, book=None):
    coord = EVControlMixin.__new__(EVControlMixin)
    coord.hass = MagicMock()
    coord._charger_adapters = {}
    coord._charger_reconcilers = {}
    coord._observer_mode = False
    coord._surplus_controller = None
    coord._external_control = book
    # the real methods, bound to this coordinator
    coord.external_yielding = MethodType(SEMCoordinator.external_yielding, coord)
    ev_dev = SimpleNamespace(_current_setpoint=0, external_yield=True)
    adapter = _RecordingAdapter(ev_dev)
    coord._charger_adapters[cid] = adapter
    power = SimpleNamespace(
        ev_power=draw_w,
        ev_power_per_charger={cid: draw_w},
        ev_connected_per_charger={cid: True},
        ev_charging_per_charger={cid: draw_w > 500},
        ev_connected=True,
        ev_charging=draw_w > 500,
    )
    return coord, ev_dev, adapter, power


def test_a_yielded_solar_only_charger_gets_no_night_stop():
    """Another app steers this charger and the user said SEM yields. At night
    the police pass for a solar_only charger used to call actuate() without
    the yield, which also stamped external_yield=False on the device, so the
    send seam let the stop through."""
    cid = "b"
    coord, ev_dev, adapter, power = _police_coord(
        cid, 7000.0, book=_yielding_book(cid))
    asyncio.run(coord._police_opted_out_charger(
        cid, ev_dev, {"id": cid, "charge_mode": "solar_only"}, power))
    assert adapter.disables == 0
    assert adapter.currents == []
    assert ev_dev.external_yield is True


def test_a_rogue_start_without_yield_is_still_stopped():
    """The police pass keeps its job (#740) when nobody else steers."""
    cid = "b"
    coord, ev_dev, adapter, power = _police_coord(
        cid, 7000.0, book=ExternalControlBook())
    asyncio.run(coord._police_opted_out_charger(
        cid, ev_dev, {"id": cid, "charge_mode": "solar_only"}, power))
    assert adapter.disables == 1


# -- H2: send() judges the service domain too ---------------------------------

from unittest.mock import AsyncMock  # noqa: E402

from custom_components.solar_energy_management.devices.base import (  # noqa: E402
    CurrentControlDevice,
    SwitchDevice,
)


def _switch_device():
    hass = MagicMock()
    hass.services.async_call = AsyncMock()
    dev = SwitchDevice(hass, device_id="hp", name="Heat pump", rated_power=2000.0)
    return dev, hass


def test_send_refuses_an_alarm_panel_service_with_no_entity():
    """An SG-Ready service saved as ``alarm_control_panel.alarm_disarm``
    before the options flow checked it names no entity — send() used to judge
    only entities, so it went out."""
    dev, hass = _switch_device()
    sent = asyncio.run(dev.send("alarm_control_panel", "alarm_disarm", {}))
    assert sent is False
    hass.services.async_call.assert_not_awaited()


def test_send_refuses_a_lock_service_for_a_load():
    """The load manager's rule refuses a lock service outright; send() now
    asks the same question for a load."""
    dev, hass = _switch_device()
    sent = asyncio.run(dev.send("lock", "unlock", {}))
    assert sent is False
    hass.services.async_call.assert_not_awaited()


def test_send_still_sends_an_ordinary_switch():
    dev, hass = _switch_device()
    sent = asyncio.run(dev.send("switch", "turn_on", {"entity_id": "switch.hp_sg1"}))
    assert sent is True


# -- H3: the legacy switch path asks the security rule -----------------------

import pytest  # noqa: E402

from .test_ownergap_legacy_shed_fence import PLUG, _lm  # noqa: E402


@pytest.mark.asyncio
async def test_a_legacy_row_on_a_security_device_is_never_switched():
    """An old discovered row (no ``control`` dict) whose switch belongs to a
    siren: the legacy path called discovery's own service call with no
    security check, though its docstring said "same gates as _send"."""
    lm = _lm()
    lm._devices[PLUG]["switch_entity"] = "siren.garden"
    assert await lm._shed_device(PLUG, "EMERGENCY") is False
    lm._device_discovery.turn_off_device.assert_not_awaited()
    lm.hass.services.async_call.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_legacy_plug_goes_out_through_the_one_seam():
    """The legacy write now goes through ``_send`` like every other load
    write: one place that holds the security rule, the observer withhold and
    the charger fence."""
    lm = _lm()
    assert await lm._shed_device(PLUG, "EMERGENCY") is True
    lm.hass.services.async_call.assert_awaited_once()
    args = lm.hass.services.async_call.await_args.args
    assert args[:2] == ("switch", "turn_off")


# -- Lint hole (b): the charger fence covers every charger target and send() -

from custom_components.solar_energy_management.features.load_management import (  # noqa: E402
    LoadManagementCoordinator,
    charger_owned,
    charger_owned_targets,
    forget_charger_owned,
    publish_charger_owned,
)


def _fence_lm():
    lm = LoadManagementCoordinator.__new__(LoadManagementCoordinator)
    lm._devices = {}
    lm.hass = MagicMock()
    lm.hass.data = {}
    lm.hass.states.get = MagicMock(
        return_value=SimpleNamespace(state="0", attributes={}))
    lm.hass.services.async_call = AsyncMock()
    lm.config_entry = SimpleNamespace(entry_id="e1")
    lm._save_device_configuration = AsyncMock()
    lm._trigger_callbacks = MagicMock()
    lm._observer_mode = False
    lm.withheld_commands = []
    return lm


def _wallbox(hass):
    """The charger as setup builds it: a real device with its own fields."""
    wb = CurrentControlDevice(
        hass=hass, device_id="wb", name="Wallbox", priority=5, min_current=6,
        max_current=16, phases=3, voltage=230.0,
        current_entity_id="number.wb_current",
        power_entity_id="sensor.wb_power")
    wb.is_charger = True
    wb.start_stop_entity = "switch.wb_charging"
    wb.start_service = "wallbox.resume"
    wb.charge_mode_entity = "select.wb_mode"
    wb.stop_entity = "button.wb_stop"
    wb.energy_entity_id = "number.wb_energy_target"
    return wb


#: the charger's settings row, as setup reads it: its phase switch lives
#: only here, never on the device
_WB_ROW = {"ev_phase_switch_entity": "switch.wb_phases",
           "ev_charger_service": "keba.set_current"}


def _setup_chargers(hass, *devices, entry_id="e1", row=None):
    """What setup does where it builds the chargers (load management or not)."""
    from custom_components.solar_energy_management.features.load_management import (
        charger_wiring_targets,
    )
    cfg = _WB_ROW if row is None else row
    return publish_charger_owned(hass, entry_id, devices,
                                 extra=charger_wiring_targets(cfg.get))


async def _register(lm):
    _setup_chargers(lm.hass, _wallbox(lm.hass))
    return await lm.register_ev_charger(
        current_control_entity="number.wb_current",
        power_entity="sensor.wb_power",
        charger_id="wb", charger_name="Wallbox",
        start_stop_entity="switch.wb_charging",
        start_stop_service="wallbox.resume",
        charge_mode_entity="select.wb_mode",
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("domain,service,data", [
    ("select", "select_option", {"entity_id": "select.wb_mode", "option": "x"}),
    ("wallbox", "resume", {}),
    ("switch", "turn_off", {"entity_id": "switch.wb_phases"}),
    ("button", "press", {"entity_id": "button.wb_stop"}),
    ("number", "set_value", {"entity_id": "number.wb_energy_target", "value": 0}),
    ("keba", "set_current", {"current": 6}),
    ("switch", "turn_off", {"entity_id": ["switch.pool", "switch.wb_charging"]}),
])
async def test_the_load_manager_writes_no_charger_target(domain, service, data):
    """The fence used to claim the switch/power/service/start_stop/status
    entity only: the charge-mode select, the start/stop service, the phase
    switch, the stop button and the energy target passed, and a list of
    entities passed too."""
    lm = _fence_lm()
    assert await _register(lm) is True
    assert await lm._send("pool", domain, service, data) is False
    lm.hass.services.async_call.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_surplus_load_writes_no_charger_target_through_send():
    """The fence lived only in the load manager; a surplus load writes through
    ``ControllableDevice.send()``, which now asks the same claimed set."""
    lm = _fence_lm()
    assert await _register(lm) is True
    dev = SwitchDevice(lm.hass, device_id="pool", name="Pool",
                       rated_power=1500.0, entity_id="switch.wb_charging")
    sent = await dev.send("switch", "turn_off", {"entity_id": "switch.wb_charging"})
    assert sent is False
    lm.hass.services.async_call.assert_not_awaited()
    # an ordinary load is not fenced
    assert await dev.send("switch", "turn_off", {"entity_id": "switch.pool"}) is True


@pytest.mark.asyncio
async def test_the_charger_still_writes_its_own_targets():
    lm = _fence_lm()
    assert await _register(lm) is True
    wb = _charger(lm.hass)
    assert await wb.send("select", "select_option",
                         {"entity_id": "select.wb_mode", "option": "x"}) is True


def test_charger_owned_targets_reads_every_entity_and_service_of_a_charger():
    """One reader for what a charger owns: every entity and service the real
    charger device carries, whatever the brand calls the field."""
    hass = MagicMock()
    wb = CurrentControlDevice(
        hass=hass, device_id="wb", name="Wallbox", priority=5,
        min_current=6, max_current=16, phases=3, voltage=230.0,
        current_entity_id="number.wb_current")
    wb.charge_mode_entity = "select.wb_mode"
    owned = charger_owned_targets(wb)
    assert "number.wb_current" in owned
    assert "select.wb_mode" in owned


# -- H4: the export cut keeps the yield --------------------------------------

from custom_components.solar_energy_management.coordinator.actuate_export import (  # noqa: E402
    actuate_export,
)
from custom_components.solar_energy_management.coordinator.charger_types import (  # noqa: E402
    ExportDecision,
    ExportIntent,
)


class _ExportAdapter:
    def __init__(self):
        self.limits: list = []
        self.releases = 0

    async def command_limit_export(self, watts):
        self.limits.append(watts)

    async def command_release_export(self):
        self.releases += 1


def test_the_export_seam_writes_nothing_while_sem_yields():
    """Another party steers the inverter and the user said SEM yields: the
    battery path wrote nothing, the export cut still wrote the inverter."""
    adapter = _ExportAdapter()
    refused = asyncio.run(actuate_export(
        ExportDecision(intent=ExportIntent.LIMIT, watts=0.0, reason="cut"),
        adapter, observer=False, yielded=True))
    assert refused is None          # a yield is not a refusal
    assert adapter.limits == [] and adapter.releases == 0


def test_the_export_seam_still_writes_when_nobody_else_steers():
    adapter = _ExportAdapter()
    asyncio.run(actuate_export(
        ExportDecision(intent=ExportIntent.LIMIT, watts=0.0, reason="cut"),
        adapter, observer=False, yielded=False))
    assert adapter.limits == [0.0]


def test_the_coordinator_passes_the_battery_yield_to_the_export_seam():
    """The cycle's export step asks the same yield as the battery path."""
    from unittest.mock import patch
    coord = SEMCoordinator.__new__(SEMCoordinator)
    coord._observer_mode = False
    coord._export_guard = None
    coord._surplus_controller = None
    coord._external_control = ExternalControlBook()
    coord._external_control.update(
        MagicMock(), {"battery": Spec(mode=MODE_YIELD)},
        now_mono=1000.0, now_wall=datetime.now(timezone.utc))
    adapter = _ExportAdapter()
    coord._export_control_adapter = lambda: adapter
    persisted: list = []

    async def _persist(engaged):
        persisted.append(engaged)
    coord._export_guard_persist = _persist
    with patch("custom_components.solar_energy_management.coordinator."
               "decide_export.decide_export",
               return_value=ExportDecision(intent=ExportIntent.LIMIT,
                                           watts=0.0, reason="cut")):
        asyncio.run(SEMCoordinator._apply_export_decision(coord, MagicMock()))
    assert adapter.limits == []
    # a cut that was not written is not remembered across a restart
    assert persisted == []


# -- H5: the peak hold is planned where SEM holds it --------------------------

from datetime import timedelta  # noqa: E402

from custom_components.solar_energy_management.coordinator.energy_planner import (  # noqa: E402
    LedgerSlot,
    build_night_ledger,
)
from custom_components.solar_energy_management.coordinator.price_view import (  # noqa: E402
    answer_for_level,
)
from custom_components.solar_energy_management.coordinator.sink_verdicts import (  # noqa: E402
    HELD,
    peak_hold_keeps,
    peak_hold_verdict,
    plan_peak_hold,
)

_T0 = datetime(2026, 12, 3, 20, 0, tzinfo=timezone.utc)
_HOLD = dict(target_w=4000.0, pack_soc=40.0, release_soc=75.0,
             sun_refills_pack=False, released=False)


def _night(dear_hours=(20,)):
    out = []
    for h in range(20, 24):
        out.append(LedgerSlot(
            start=_T0.replace(hour=h), end=_T0.replace(hour=h) + timedelta(hours=1),
            price=0.30, home_w=800.0, import_peak=h in dear_hours))
    return out


@pytest.mark.parametrize("level", ["cheap", "normal", "expensive", "very_expensive"])
@pytest.mark.parametrize("soc,refills,released", [
    (40.0, False, False), (90.0, True, False), (90.0, None, False),
    (90.0, False, False), (70.0, True, True), (60.0, True, True)])
def test_plan_and_live_ask_one_peak_hold_rule(level, soc, refills, released):
    """The live verdict HELD exactly where the plan's predicate keeps the
    pack (the budget known, a limit set): one rule, two readers."""
    live = peak_hold_verdict(
        level=level, target_w=4000.0, allowance_known=True, pack_soc=soc,
        release_soc=75.0, sun_refills_pack=refills, released=released)
    plan = peak_hold_keeps(
        dear=answer_for_level(level).peak, target_w=4000.0, pack_soc=soc,
        release_soc=75.0, sun_refills_pack=refills, released=released)
    assert (live.state == HELD) is plan


def test_the_plan_keeps_the_pack_in_the_hours_the_peak_hold_holds():
    """Before #1460 the walk ignored the peak hold: the Plan card showed the
    pack covering the house while live kept it and the house bought."""
    ledger = build_night_ledger(
        _night(), soc_kwh=6.0, floor_kwh=0.0, max_discharge_w=5000.0,
        peak_limit_w=5000.0, capacity_kwh=15.0, peak_hold=_HOLD)
    kept = {s.start.hour: s.pack_kept for s in ledger}
    assert kept == {20: False, 21: True, 22: True, 23: True}


def test_without_the_peak_hold_the_walk_is_unchanged():
    a = build_night_ledger(
        _night(), soc_kwh=6.0, floor_kwh=0.0, max_discharge_w=5000.0,
        peak_limit_w=5000.0, capacity_kwh=15.0)
    b = build_night_ledger(
        _night(), soc_kwh=6.0, floor_kwh=0.0, max_discharge_w=5000.0,
        peak_limit_w=5000.0, capacity_kwh=15.0, peak_hold=None)
    assert [(s.pack_kept, s.home_grid_w, s.soc_kwh) for s in a] == \
           [(s.pack_kept, s.home_grid_w, s.soc_kwh) for s in b]
    assert not any(s.pack_kept for s in a)


def test_plan_peak_hold_is_off_with_its_switch():
    assert plan_peak_hold({"battery_peak_hold_enabled": False}) is False
    assert plan_peak_hold({"battery_peak_hold_enabled": True}) is True
    # a pack SEM leaves to the inverter is not held live, so not planned
    assert plan_peak_hold({"battery_peak_hold_enabled": True,
                           "battery_mode": "off"}) is False


# -- Review round 1: the role, not the class; the cable lock by id; the ledger -

from custom_components.solar_energy_management.devices.base import (  # noqa: E402
    BandedCurrentLoad,
)


def _banded_load(hass):
    return BandedCurrentLoad(
        hass=hass, device_id="heater", name="Heater", priority=5,
        min_current=6, max_current=16, phases=1, voltage=230.0,
        current_entity_id="number.heater_current")


@pytest.mark.asyncio
async def test_a_load_driven_by_amperes_is_fenced_like_any_load():
    """A banded load subclasses the charger's class. ``send()`` judged "is a
    charger" by class, so it skipped the fence and the lock rule."""
    lm = _fence_lm()
    assert await _register(lm) is True
    dev = _banded_load(lm.hass)
    assert await dev.send("switch", "turn_off",
                          {"entity_id": "switch.wb_charging"}) is False
    assert await dev.send("lock", "unlock",
                          {"entity_id": "lock.front_door"}) is False
    lm.hass.services.async_call.assert_not_awaited()


def _charger(hass, **extra):
    wb = _wallbox(hass)
    for k, v in extra.items():
        setattr(wb, k, v)
    return wb


@pytest.mark.parametrize("payload", [
    {"entity_id": "lock.front_door"}, {"entity_id": "lock.wb_cable"}, {}])
def test_a_charger_writes_no_lock(payload):
    """No charger setting names a lock, so the old "cable lock" exception
    never fired; a lock is refused for a charger like for any device."""
    hass = MagicMock()
    hass.services.async_call = AsyncMock()
    wb = _charger(hass)
    assert asyncio.run(wb.send("lock", "unlock", payload)) is False
    hass.services.async_call.assert_not_awaited()


def _orphan(hass, entity):
    from custom_components.solar_energy_management.features.shed_ledger import (
        OrphanRecovery,
    )
    rec = OrphanRecovery.__new__(OrphanRecovery)
    rec.hass = hass
    rec._observer = lambda: False
    rec.ledger = SimpleNamespace(records={"x": {"entity": entity}},
                                 async_drop=AsyncMock())
    return rec


@pytest.mark.asyncio
@pytest.mark.parametrize("entity", ["siren.garden", "switch.wb_charging"])
async def test_the_shed_ledger_restore_asks_the_load_rules(entity, monkeypatch):
    """With load management off, the ledger puts a shed load back on its own.
    Its write skipped the security rule and the charger fence."""
    from custom_components.solar_energy_management.features import shed_ledger
    hass = MagicMock()
    hass.data = {}
    hass.services.async_call = AsyncMock()
    lm = _fence_lm()
    lm.hass = hass
    assert await _register(lm) is True
    monkeypatch.setattr(shed_ledger, "resolve", lambda rec, state: (
        shed_ledger.RESTORE, (entity.split(".")[0], "turn_on",
                              {"entity_id": entity})))
    rec = _orphan(hass, entity)
    await rec._one("x", rec.ledger.records["x"])
    hass.services.async_call.assert_not_awaited()
    # a refused write is not a restore: the record stays
    rec.ledger.async_drop.assert_not_awaited()


@pytest.mark.asyncio
async def test_the_shed_ledger_still_restores_an_ordinary_plug(monkeypatch):
    from custom_components.solar_energy_management.features import shed_ledger
    hass = MagicMock()
    hass.data = {}
    hass.services.async_call = AsyncMock()
    monkeypatch.setattr(shed_ledger, "resolve", lambda rec, state: (
        shed_ledger.RESTORE, ("switch", "turn_on", {"entity_id": "switch.pool"})))
    rec = _orphan(hass, "switch.pool")
    await rec._one("x", rec.ledger.records["x"])
    hass.services.async_call.assert_awaited_once()


# -- Review round 2: the fence holds with load management off ----------------

@pytest.mark.asyncio
async def test_with_load_management_off_a_load_cannot_write_the_wallbox():
    """The set used to be published by the load manager only: with load
    management off it was empty, and nothing was fenced."""
    hass = MagicMock()
    hass.data = {}
    hass.services.async_call = AsyncMock()
    _setup_chargers(hass, _wallbox(hass))          # no load manager at all
    load = _banded_load(hass)
    assert await load.send("switch", "turn_off",
                           {"entity_id": "switch.wb_charging"}) is False
    assert await load.send("select", "select_option",
                           {"entity_id": "select.wb_mode", "option": "x"}) is False
    hass.services.async_call.assert_not_awaited()


@pytest.mark.asyncio
async def test_with_load_management_off_the_ledger_restores_no_charger_entity(
        monkeypatch):
    from custom_components.solar_energy_management.features import shed_ledger
    hass = MagicMock()
    hass.data = {}
    hass.services.async_call = AsyncMock()
    _setup_chargers(hass, _wallbox(hass))
    monkeypatch.setattr(shed_ledger, "resolve", lambda rec, state: (
        shed_ledger.RESTORE, ("switch", "turn_on",
                              {"entity_id": "switch.wb_charging"})))
    rec = _orphan(hass, "switch.wb_charging")
    await rec._one("x", rec.ledger.records["x"])
    hass.services.async_call.assert_not_awaited()
    rec.ledger.async_drop.assert_not_awaited()


def test_a_charger_added_or_removed_updates_the_set():
    """Adding or removing a charger reloads the entry; setup publishes the
    set again, whole, and unload forgets it."""
    hass = MagicMock()
    hass.data = {}
    wb = _wallbox(hass)
    second = CurrentControlDevice(
        hass=hass, device_id="go", name="go-e", priority=5, min_current=6,
        max_current=16, phases=3, voltage=230.0,
        current_entity_id="number.go_current")
    second.is_charger = True
    _setup_chargers(hass, wb)
    assert "number.go_current" not in charger_owned(hass)
    assert "switch.wb_phases" in charger_owned(hass)        # from its settings
    _setup_chargers(hass, wb, second)                       # added
    assert "number.go_current" in charger_owned(hass)
    _setup_chargers(hass, second, row={})                   # first removed
    assert "switch.wb_charging" not in charger_owned(hass)
    assert "number.go_current" in charger_owned(hass)
    forget_charger_owned(hass, "e1")                        # unloaded
    assert charger_owned(hass) == frozenset()


# -- Review round 3: the set exists before anything can restore a load -------

from pathlib import Path  # noqa: E402

_PKG = Path(__file__).resolve().parent.parent


def test_setup_publishes_the_set_before_load_management_and_the_first_refresh():
    """Load management initialises, and the first refresh runs, before setup
    builds the chargers. A restore in that gap saw no charger-owned set."""
    src = (_PKG / "__init__.py").read_text(encoding="utf-8")
    early = src.index("publish_charger_owned(\n        hass, entry.entry_id, (),")
    assert early < src.index("await coordinator.async_initialize_load_management(entry)")
    assert early < src.index("await coordinator.async_config_entry_first_refresh()")


@pytest.mark.asyncio
async def test_a_restore_during_setup_writes_no_charger_target(monkeypatch):
    """The set setup publishes from the charger settings alone, before any
    charger device exists: an old shed record naming the wallbox's phase
    switch is not restored."""
    from custom_components.solar_energy_management.features import shed_ledger
    from custom_components.solar_energy_management.features.load_management import (
        charger_config_targets,
    )
    hass = MagicMock()
    hass.data = {}
    hass.services.async_call = AsyncMock()
    config = {"ev_chargers": [{"id": "wb", **_WB_ROW,
                               "ev_start_stop_entity": "switch.wb_charging"}]}
    publish_charger_owned(hass, "e1", (), extra=charger_config_targets(config))
    for entity in ("switch.wb_phases", "switch.wb_charging"):
        monkeypatch.setattr(shed_ledger, "resolve", lambda rec, state, e=entity: (
            shed_ledger.RESTORE, ("switch", "turn_on", {"entity_id": e})))
        rec = _orphan(hass, entity)
        await rec._one("x", rec.ledger.records["x"])
        hass.services.async_call.assert_not_awaited()
        rec.ledger.async_drop.assert_not_awaited()


def test_charger_config_targets_reads_every_row_and_the_flat_keys():
    from custom_components.solar_energy_management.features.load_management import (
        charger_config_targets,
    )
    cfg = {"ev_start_stop_entity": "switch.flat_charging",
           "ev_chargers": [{"ev_phase_switch_entity": "switch.a_phases"},
                           {"ev_charge_mode_start": "Fast",
                            "ev_current_control_entity": "number.b_current"}]}
    got = charger_config_targets(cfg)
    assert {"switch.flat_charging", "switch.a_phases", "number.b_current"} <= got
    assert "Fast" not in got
