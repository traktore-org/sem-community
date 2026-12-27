"""#1498 — the export limit put back after a restart, to the wrong inverter.

Found while fixing #1495. A restart while SEM holds an export cut saves how
to put the old limit back (a service call per battery). Two holes:

* the saved put-back went to the first adapter built for its battery. A
  generic battery built before the brand loads took it and kept nothing of
  it; the brand's adapter built later found nothing, so the release took the
  cap off instead of the mode SEM found.
* a cut made through a battery that is gone has no adapter. The release then
  went to any adapter with export control, which wrote its own "no cap".

The saved put-back now stays saved until an adapter that sends exactly it
takes it, or until it is sent as saved and lands.
"""
from __future__ import annotations

import ast
import inspect
import textwrap
from functools import partial
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from custom_components.solar_energy_management.coordinator import battery_cycle
from custom_components.solar_energy_management.coordinator.battery_adapters.deye import (
    DeyeBatteryAdapter,
)
from custom_components.solar_energy_management.coordinator.battery_adapters.generic import (
    GenericBatteryAdapter,
)
from custom_components.solar_energy_management.coordinator.battery_adapters.goodwe import (
    GoodWeBatteryAdapter,
)
from custom_components.solar_energy_management.coordinator.battery_adapters.huawei import (
    HuaweiBatteryAdapter,
)
from custom_components.solar_energy_management.coordinator.charger_types import ExportIntent
from custom_components.solar_energy_management.coordinator.coordinator import SEMCoordinator
from custom_components.solar_energy_management.coordinator.export_guard import (
    RELEASE_RETRY_S,
)
from custom_components.solar_energy_management.coordinator.sink_verdicts import (
    CLOSED,
    OPEN,
    SinkVerdict,
)

LIMIT = "number.inv_export_limit"
READBACK = "sensor.inverter_active_power_control"
ENGAGE, RELEASE = 120.0, 300.0
#: what a previous lifetime saved: the Huawei inverter was under the grid
#: operator's DI scheduling before SEM cut it
DI = {"domain": "huawei_solar", "service": "set_di_active_power_scheduling",
      "data": {"device_id": "dev-inv"}}
NUMBER = {"domain": "number", "service": "set_value",
          "data": {"entity_id": LIMIT, "value": 9000.0}}


class CloudError(Exception):
    pass


class _Hass:
    """Home Assistant's service rule: a refusal reaches the caller only with
    ``blocking=True``. The inverter's mode reads SEM's own cut."""

    def __init__(self):
        self._states = {
            LIMIT: SimpleNamespace(state="0.0", attributes={}),
            READBACK: SimpleNamespace(state="Zero Power", attributes={}),
        }
        self.calls: list[tuple] = []
        self.refuse = 0
        self.states = SimpleNamespace(get=self._states.get)
        self.services = SimpleNamespace(async_call=self._call)

    async def _call(self, domain, service, data, blocking=False, **kw):
        self.calls.append((domain, service, dict(data), blocking))
        if self.refuse > 0:
            self.refuse -= 1
            if blocking:
                raise CloudError("integration not loaded")
            return None
        if domain == "number" and service == "set_value":
            self._states[data["entity_id"]] = SimpleNamespace(
                state=str(data["value"]), attributes={})

    def services_called(self):
        return [(c[0], c[1], c[2].get("device_id")) for c in self.calls]


class _Store:
    def __init__(self, rec=None):
        self.rec = rec
        self.saved: list = []

    async def async_load(self):
        return self.rec

    async def async_save(self, data):
        self.saved.append(data)
        self.rec = data


def _huawei(hass, device="dev-inv"):
    return HuaweiBatteryAdapter(hass, {
        "inverter_device_id": "dev-b", "export_device_id": device,
        "export_guard_override_external": True,
        "export_control_readback_entity": READBACK})


def _generic(hass, number=None):
    return GenericBatteryAdapter(hass, {"export_limit_entity": number} if number else {})


def _live(hass, store, adapters=None, observer=False):
    """The real export chain of the coordinator, bound to a fake."""
    fake = SimpleNamespace(
        hass=hass, config={"export_guard_enabled": True}, _observer_mode=observer,
        _export_guard=None, _export_guard_adopted=False, _export_command=None,
        _sink_verdicts={}, _battery_adapters=dict(adapters or {}),
        _surplus_controller=MagicMock(), _export_guard_store=lambda: store,
    )
    for name in ("export_release_recipes", "_export_guard_persist", "_export_guard_adopt",
                 "_ensure_export_guard", "_compute_export_command", "_apply_export_decision",
                 "_export_control_adapter", "_publish_export_guard_state",
                 "_primary_battery_adapter", "async_release_export_guard",
                 "_adopt_pending_export_prior", "_keep_export_cut_of"):
        setattr(fake, name, partial(getattr(SEMCoordinator, name), fake))
    return fake


def _tick(fake, verdict, export_w, now):
    fake._sink_verdicts = {"grid_export": SinkVerdict("grid_export", verdict, "t")}
    fake._compute_export_command(
        SimpleNamespace(grid_export_power=export_w, grid_power_unavailable=False), now=now)


async def _write(fake):
    await fake._apply_export_decision(SimpleNamespace(
        export_command=fake._export_command, export_guard_enabled=True))


async def _cycle(fake, verdict, export_w, now):
    await fake._ensure_export_guard()
    _tick(fake, verdict, export_w, now)
    await _write(fake)


def _build(fake, bid, adapter):
    """What the battery pipeline does when it stores an adapter."""
    fake._battery_adapters[bid] = adapter
    fake._adopt_pending_export_prior(bid, adapter)


def _engaged(recipes):
    return _Store({"engaged": True, "since": "t", "recipes": recipes})


# ── the issue, part 2: a brand that loads after SEM ──────────────────────
@pytest.mark.asyncio
class TestALateBrand:
    async def test_the_generic_battery_leaves_the_put_back_for_the_brand(self):
        hass = _Hass()
        fake = _live(hass, _engaged({"b1": DI}))
        await _cycle(fake, CLOSED, 3000.0, 0.0)            # first tick, no adapter
        gen = _generic(hass)
        _build(fake, "b1", gen)                            # brand not loaded yet
        assert not gen.holds_export_cut(), "a generic battery cannot send it"
        hw = _huawei(hass)                                 # the brand loaded
        fake._keep_export_cut_of("b1", gen)
        _build(fake, "b1", hw)
        assert hw.holds_export_cut()
        assert hw.export_release_recipe() == DI
        await _cycle(fake, OPEN, 0.0, 1000.0)
        await _cycle(fake, OPEN, 0.0, 1000.0 + RELEASE + 1)
        assert ("huawei_solar", "set_di_active_power_scheduling", "dev-inv") \
            in hass.services_called()
        assert all(c[1] != "set_maximum_feed_grid_power_percent" for c in hass.calls), \
            "the cap was taken off instead of the mode SEM found"
        assert fake._export_guard.state == "idle"

    async def test_a_release_before_the_brand_loads_sends_the_saved_put_back(self):
        hass = _Hass()
        store = _engaged({"b1": DI})
        fake = _live(hass, store)
        await _cycle(fake, OPEN, 0.0, 1000.0)
        _build(fake, "b1", _generic(hass))
        await _cycle(fake, OPEN, 0.0, 1000.0 + RELEASE + 1)
        assert hass.calls == [("huawei_solar", "set_di_active_power_scheduling",
                               {"device_id": "dev-inv"}, True)]
        assert store.rec == {"engaged": False}
        assert not fake._export_priors_pending

    async def test_a_refused_saved_put_back_stays_saved_and_goes_out_again(self):
        hass = _Hass()
        store = _engaged({"b1": DI})
        fake = _live(hass, store)
        await _cycle(fake, OPEN, 0.0, 1000.0)
        _build(fake, "b1", _generic(hass))
        hass.refuse = 1                                    # brand still loading
        t = 1000.0 + RELEASE + 1
        await _cycle(fake, OPEN, 0.0, t)
        assert fake._export_guard.state == "releasing"
        assert store.rec["engaged"] is True and store.rec["recipes"]["b1"] == DI
        assert fake._export_priors_pending == {"b1": DI}
        assert fake.export_release_recipes() == {"b1": DI}
        await _cycle(fake, OPEN, 0.0, t + RELEASE_RETRY_S + 2)
        assert len(hass.calls) == 2 and hass.calls[-1][1] == "set_di_active_power_scheduling"
        assert store.rec == {"engaged": False}

    async def test_the_release_in_the_cycle_the_brand_loads_keeps_the_put_back(self):
        """The guard reads "idle" from the tick that sends the release; the
        battery loop runs before the write. An upgrade in that cycle
        cleared the saved put-back, and the release took the cap off."""
        hass = _Hass()
        fake = _live(hass, _engaged({"b1": DI}))
        await _cycle(fake, OPEN, 0.0, 1000.0)
        gen = _generic(hass)
        _build(fake, "b1", gen)
        await fake._ensure_export_guard()
        _tick(fake, OPEN, 0.0, 1000.0 + RELEASE + 1)       # the release is due
        assert fake._export_guard.state == "idle"
        fake._keep_export_cut_of("b1", gen)                # the battery loop
        _build(fake, "b1", _huawei(hass))
        await _write(fake)
        assert ("huawei_solar", "set_di_active_power_scheduling", "dev-inv") \
            in hass.services_called()
        assert all(c[1] != "set_maximum_feed_grid_power_percent" for c in hass.calls)

    async def test_a_cut_the_generic_battery_made_moves_to_the_brand(self):
        """A cut made in this lifetime through the generic battery's own
        number, then the brand loads: the old adapter's put-back is kept."""
        hass = _Hass()
        hass._states[LIMIT] = SimpleNamespace(state="9000", attributes={})
        store = _Store()
        gen = _generic(hass, LIMIT)
        fake = _live(hass, store, {"b1": gen})
        for t in (0.0, 60.0, ENGAGE + 10):
            await _cycle(fake, CLOSED, 3000.0, t)
        assert gen.holds_export_cut() and hass._states[LIMIT].state == "0.0"
        hw = _huawei(hass)
        fake._keep_export_cut_of("b1", gen)
        _build(fake, "b1", hw)
        assert hw.holds_export_cut() and hw.export_release_recipe() == NUMBER
        await _cycle(fake, OPEN, 0.0, 1000.0)
        await _cycle(fake, OPEN, 0.0, 1000.0 + RELEASE + 1)
        assert hass._states[LIMIT].state == "9000.0"
        assert store.rec == {"engaged": False}

    async def test_an_adapter_that_holds_nothing_saves_nothing(self):
        hass = _Hass()
        fake = _live(hass, _Store({"engaged": False}))
        await _cycle(fake, OPEN, 0.0, 0.0)
        fake._keep_export_cut_of("b1", _generic(hass, LIMIT))
        assert not getattr(fake, "_export_priors_pending", None)


# ── the issue, part 1: a battery that is gone ────────────────────────────
@pytest.mark.asyncio
class TestABatteryThatIsGone:
    async def test_its_put_back_is_sent_and_the_other_inverter_is_untouched(self):
        hass = _Hass()
        store = _engaged({"b2": DI})
        other = _huawei(hass, device="dev-other")          # never cut by SEM
        fake = _live(hass, store, {"b1": other})
        await _cycle(fake, OPEN, 0.0, 1000.0)
        assert not other.holds_export_cut()
        await _cycle(fake, OPEN, 0.0, 1000.0 + RELEASE + 1)
        assert hass.services_called() == [
            ("huawei_solar", "set_di_active_power_scheduling", "dev-inv")]
        assert store.rec == {"engaged": False}

    async def test_the_store_and_the_removal_keep_its_put_back(self):
        hass = _Hass()
        fake = _live(hass, _engaged({"b2": DI}), {"b1": _generic(hass)})
        await _cycle(fake, CLOSED, 3000.0, 0.0)
        assert fake.export_release_recipes() == {"b2": DI}

    async def test_disable_sends_its_put_back(self):
        hass = _Hass()
        store = _engaged({"b2": DI})
        fake = _live(hass, store, {"b1": _generic(hass)})
        await fake._ensure_export_guard()
        said = await fake.async_release_export_guard(reason="disabled")
        assert hass.calls == [("huawei_solar", "set_di_active_power_scheduling",
                               {"device_id": "dev-inv"}, True)]
        assert "b2" in said and store.rec == {"engaged": False}

    async def test_disable_keeps_a_refused_put_back(self):
        hass = _Hass()
        hass.refuse = 1
        store = _engaged({"b2": DI})
        fake = _live(hass, store, {"b1": _generic(hass)})
        await fake._ensure_export_guard()
        said = await fake.async_release_export_guard(reason="disabled")
        assert "b2" in said and "kept" in said
        assert store.rec["engaged"] is True and store.rec["recipes"] == {"b2": DI}

    async def test_observer_mode_sends_nothing(self):
        hass = _Hass()
        fake = _live(hass, _engaged({"b2": DI}), {"b1": _generic(hass)}, observer=True)
        await _cycle(fake, OPEN, 0.0, 1000.0)
        await _cycle(fake, OPEN, 0.0, 1000.0 + RELEASE + 1)
        assert hass.calls == []

    async def test_a_holder_and_a_saved_put_back_are_both_sent(self):
        hass = _Hass()
        hass._states[LIMIT] = SimpleNamespace(state="0.0", attributes={})
        store = _engaged({"b1": NUMBER, "b2": DI})
        gen = _generic(hass, LIMIT)
        fake = _live(hass, store, {"b1": gen})
        await _cycle(fake, OPEN, 0.0, 1000.0)
        assert gen.holds_export_cut()
        await _cycle(fake, OPEN, 0.0, 1000.0 + RELEASE + 1)
        assert hass._states[LIMIT].state == "9000.0"
        assert ("huawei_solar", "set_di_active_power_scheduling", "dev-inv") \
            in hass.services_called()
        assert store.rec == {"engaged": False}


# ── who may take a saved put-back ────────────────────────────────────────
class TestReplaysExportPrior:
    def test_generic_takes_only_its_own_number(self):
        hass = _Hass()
        gen = _generic(hass, LIMIT)
        assert gen.replays_export_prior(NUMBER)
        other = dict(NUMBER, data={"entity_id": "number.other", "value": 9000.0})
        assert not gen.replays_export_prior(other)
        assert not gen.replays_export_prior(DI)
        assert not _generic(hass).replays_export_prior(NUMBER)

    def test_the_question_adopts_nothing(self):
        gen = _generic(_Hass(), LIMIT)
        assert gen.replays_export_prior(NUMBER)
        assert not gen.holds_export_cut()
        assert getattr(gen, "_export_prior", None) is None

    def test_huawei_takes_its_saved_mode(self):
        assert _huawei(_Hass()).replays_export_prior(DI)

    def test_a_brand_with_no_export_control_takes_nothing(self):
        gw = GoodWeBatteryAdapter(MagicMock(), {})
        assert not gw.replays_export_prior(DI)
        assert not gw.replays_export_prior(NUMBER)

    def test_deye_takes_only_its_own_select(self):
        a = DeyeBatteryAdapter.__new__(DeyeBatteryAdapter)
        a._system_work_mode_entity = "select.deye_mode"
        own = {"domain": "select", "service": "select_option",
               "data": {"entity_id": "select.deye_mode", "option": "Selling First"}}
        assert a.replays_export_prior(own)
        assert not a.replays_export_prior(
            dict(own, data={"entity_id": "select.other", "option": "Selling First"}))

    @pytest.mark.parametrize("bad", [None, {}, {"domain": "x"}, "text",
                                     {"domain": "a", "service": "b", "data": "c"}])
    def test_a_broken_record_is_taken_by_nobody(self, bad):
        assert not _huawei(_Hass()).replays_export_prior(bad)


@pytest.mark.asyncio
async def test_a_broken_saved_record_is_not_kept():
    hass = _Hass()
    fake = _live(hass, _engaged({"b1": {"service": "x"}, "b2": DI}))
    await fake._ensure_export_guard()
    assert fake._export_priors_pending == {"b2": DI}


# ── the Deye sibling: a cut with nothing to put back ─────────────────────
def _deye(mode):
    a = DeyeBatteryAdapter.__new__(DeyeBatteryAdapter)
    a._system_work_mode_control = True
    a._system_work_mode_entity = "select.deye_mode"
    a._system_work_mode_options = {"selling_first": "Selling First",
                                   "zero_export_to_load": "Zero Export To Load",
                                   "zero_export_to_ct": "Zero Export To CT"}
    a._select_option = lambda ent: mode
    a.writes = []

    async def _wv(ent, option, kind, answer_s=None):
        a.writes.append(option)
        return True
    a._write_and_verify = _wv
    return a


@pytest.mark.asyncio
class TestDeyeCutsOnlyWhatItCanPutBack:
    async def test_an_unreadable_mode_is_not_cut(self):
        a = _deye(None)
        with pytest.raises(NotImplementedError, match="nothing to restore to"):
            await a.command_limit_export(0.0)
        assert a.writes == [] and not a.holds_export_cut()
        row = a.export_dry_run(ExportIntent.LIMIT, 0.0)
        assert row["service"] is None and "nothing to restore to" in row["why"]

    async def test_a_read_mode_is_cut_and_put_back(self):
        a = _deye("Selling First")
        await a.command_limit_export(0.0)
        assert a.writes == ["Zero Export To Load"] and a.holds_export_cut()
        assert a.export_release_recipe()["data"]["option"] == "Selling First"
        assert a.export_dry_run(ExportIntent.LIMIT, 0.0)["service"] == "select.select_option"


# ── where the pipeline replaces an adapter ───────────────────────────────
def test_the_upgrade_saves_the_old_adapters_cut_before_replacing_it():
    src = textwrap.dedent(inspect.getsource(battery_cycle.BatteryCycleMixin._run_battery_pipeline))
    tree = ast.parse(src)
    keeps, rebinds = [], []
    for node in ast.walk(tree):
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                and node.func.attr == "_keep_export_cut_of"):
            keeps.append(node.lineno)
        if (isinstance(node, ast.Assign) and len(node.targets) == 1
                and isinstance(node.targets[0], ast.Name) and node.targets[0].id == "adapter"
                and isinstance(node.value, ast.Name) and node.value.id == "_rebuilt"):
            rebinds.append(node.lineno)
    assert len(rebinds) == 1 and len(keeps) == 1 and keeps[0] < rebinds[0]


@pytest.mark.asyncio
async def test_huawei_sends_a_saved_put_back_without_finding_its_device():
    """The saved put-back names its device. Taken, then refused because the
    lookup found no device, it could never go out in this lifetime."""
    hass = _Hass()
    hw = HuaweiBatteryAdapter(hass, {"inverter_device_id": "dev-b"})
    hw._export_device_id_cache = ""                       # lookup found nothing
    assert hw.replays_export_prior(DI)
    hw.adopt_export_prior(DI)
    await hw.command_release_export()
    assert hass.calls == [("huawei_solar", "set_di_active_power_scheduling",
                           {"device_id": "dev-inv"}, True)]
    assert not hw.holds_export_cut()
    with pytest.raises(NotImplementedError, match="no Huawei"):
        await hw.command_release_export()                 # nothing saved, no device


# ── review: the cases the first build missed ─────────────────────────────
@pytest.mark.asyncio
class TestReview:
    async def test_a_generic_cut_survives_an_upgrade_in_the_release_cycle(self):
        """The guard reads idle from the tick that sends the release, so the
        old adapter's cut was not saved and the release took the cap off."""
        hass = _Hass()
        hass._states[LIMIT] = SimpleNamespace(state="9000", attributes={})
        store = _Store()
        gen = _generic(hass, LIMIT)
        fake = _live(hass, store, {"b1": gen})
        for t in (0.0, 60.0, ENGAGE + 10):
            await _cycle(fake, CLOSED, 3000.0, t)
        await _cycle(fake, OPEN, 0.0, 1000.0)
        _tick(fake, OPEN, 0.0, 1000.0 + RELEASE + 1)       # the release is due
        fake._keep_export_cut_of("b1", gen)                # the battery loop
        _build(fake, "b1", _huawei(hass))
        await _write(fake)
        assert hass._states[LIMIT].state == "9000.0"
        assert all(c[1] != "set_maximum_feed_grid_power_percent" for c in hass.calls)
        assert store.rec == {"engaged": False}

    async def test_two_saved_put_backs_and_both_adapters_built_both_go_back(self):
        """Only one adapter may hold the cut: the release asks one. The other
        put-back stays saved and is sent as saved."""
        hass = _Hass()
        store = _engaged({"b1": NUMBER, "b2": DI})
        gen, hw = _generic(hass, LIMIT), _huawei(hass)
        fake = _live(hass, store)
        await _cycle(fake, OPEN, 0.0, 1000.0)
        _build(fake, "b1", gen)
        _build(fake, "b2", hw)
        assert gen.holds_export_cut() and not hw.holds_export_cut()
        assert fake._export_priors_pending == {"b2": DI}
        await _cycle(fake, OPEN, 0.0, 1000.0 + RELEASE + 1)
        assert hass._states[LIMIT].state == "9000.0"
        assert [c[1] for c in hass.calls] == [
            "set_value", "set_di_active_power_scheduling"], "the older value goes last"
        assert store.rec == {"engaged": False}

    async def test_the_first_tick_adoption_keeps_one_holder(self):
        hass = _Hass()
        gen, hw = _generic(hass, LIMIT), _huawei(hass)
        fake = _live(hass, _engaged({"b1": NUMBER, "b2": DI}), {"b1": gen, "b2": hw})
        await fake._ensure_export_guard()
        assert gen.holds_export_cut() and not hw.holds_export_cut()
        assert fake._export_priors_pending == {"b2": DI}

    async def test_a_part_that_went_back_leaves_the_store(self):
        hass = _Hass()
        store = _engaged({"b1": NUMBER, "b2": DI})
        fake = _live(hass, store, {"b1": _generic(hass, LIMIT)})
        await _cycle(fake, OPEN, 0.0, 1000.0)
        hass.refuse = 1                                    # the number says no
        await _cycle(fake, OPEN, 0.0, 1000.0 + RELEASE + 1)
        assert fake._export_guard.state == "releasing"
        assert store.rec["engaged"] is True
        assert store.rec["recipes"] == {"b1": NUMBER}, "b2 went back"

    async def test_the_observer_row_shows_the_saved_put_back(self):
        hass = _Hass()
        fake = _live(hass, _engaged({"b2": DI}), {"b1": _huawei(hass, "dev-other")},
                     observer=True)
        await _cycle(fake, OPEN, 0.0, 1000.0)
        await _cycle(fake, OPEN, 0.0, 1000.0 + RELEASE + 1)
        assert hass.calls == []
        rows = [r for r in fake._export_withheld if not r.get("standing")]
        assert rows and rows[0]["service"] == "huawei_solar.set_di_active_power_scheduling"
        assert rows[0]["data"] == {"device_id": "dev-inv"}


@pytest.mark.asyncio
async def test_with_the_battery_removed_the_saved_put_back_still_goes_out():
    """No battery module: the battery pipeline returned before the export
    write, so a cut saved before the battery went away was never put back."""
    from custom_components.solar_energy_management.coordinator.install_modules import (
        Module,
        Presence,
    )
    hass = _Hass()
    store = _engaged({"primary": DI})
    fake = _live(hass, store)
    fake.setup_presence = {Module.BATTERY: Presence.ABSENT}
    fake._run_battery_pipeline = partial(
        battery_cycle.BatteryCycleMixin._run_battery_pipeline, fake)

    async def _absent_cycle(now):
        await fake._ensure_export_guard()
        _tick(fake, OPEN, 0.0, now)
        fake._cycle_fleet_state = SimpleNamespace(
            export_command=fake._export_command, export_guard_enabled=True)
        await fake._run_battery_pipeline(SimpleNamespace(), SimpleNamespace(), "idle")

    await _absent_cycle(1000.0)
    await _absent_cycle(1000.0 + RELEASE + 1)
    assert hass.calls == [("huawei_solar", "set_di_active_power_scheduling",
                           {"device_id": "dev-inv"}, True)]
    assert store.rec == {"engaged": False}
    assert fake._battery_adapters == {}, "no battery adapter is built"


# ── review 2 ─────────────────────────────────────────────────────────────
def _absent(fake):
    from custom_components.solar_energy_management.coordinator.install_modules import (
        Module,
        Presence,
    )
    fake.setup_presence = {Module.BATTERY: Presence.ABSENT}
    fake._run_battery_pipeline = partial(
        battery_cycle.BatteryCycleMixin._run_battery_pipeline, fake)

    async def _cycle_absent(verdict, export_w, now):
        await fake._ensure_export_guard()
        _tick(fake, verdict, export_w, now)
        fake._cycle_fleet_state = SimpleNamespace(
            export_command=fake._export_command, export_guard_enabled=True)
        await fake._run_battery_pipeline(SimpleNamespace(), SimpleNamespace(), "idle")
    return _cycle_absent


@pytest.mark.asyncio
class TestNoBatteryModule:
    async def test_an_adapter_from_the_first_refresh_makes_no_new_cut(self):
        """The first refresh runs before the module answer and may cache an
        adapter. With the battery absent SEM cuts nothing through it."""
        hass = _Hass()
        hass._states[LIMIT] = SimpleNamespace(state="9000", attributes={})
        fake = _live(hass, _Store(), {"primary": _generic(hass, LIMIT)})
        cycle = _absent(fake)
        for t in (0.0, 60.0, ENGAGE + 10):
            await cycle(CLOSED, 3000.0, t)
        assert hass.calls == []
        assert fake._export_guard.state == "refused"
        assert "no battery module" in fake._export_guard.reason
        for t in (1000.0, 1000.0 + RELEASE + 1):
            await cycle(OPEN, 0.0, t)
        assert hass.calls == [], "nothing was cut, nothing is released"

    async def test_a_cached_adapter_that_never_cut_gets_no_release(self):
        hass = _Hass()
        store = _engaged({"b2": DI})
        other = _huawei(hass, device="dev-other")
        fake = _live(hass, store, {"primary": other})
        cycle = _absent(fake)
        await cycle(OPEN, 0.0, 1000.0)
        await cycle(OPEN, 0.0, 1000.0 + RELEASE + 1)
        assert hass.services_called() == [
            ("huawei_solar", "set_di_active_power_scheduling", "dev-inv")]
        assert store.rec == {"engaged": False}


@pytest.mark.asyncio
class TestTheOlderValueWins:
    async def test_the_store_keeps_the_saved_value_over_a_newer_cut(self):
        """A refused saved put-back, then a new cut through the same battery
        reads SEM's own "Zero Power" as what it found. The store must keep
        the saved mode, or a restart puts back zero export."""
        hass = _Hass()
        store = _engaged({"b1": DI})
        fake = _live(hass, store)
        await _cycle(fake, OPEN, 0.0, 1000.0)
        hw = _huawei(hass)
        _tick(fake, OPEN, 0.0, 1000.0 + RELEASE + 1)       # the release is due
        _build(fake, "b1", hw)                             # built in that cycle
        hass.refuse = 1
        await _write(fake)
        assert not hw.holds_export_cut() and fake._export_priors_pending == {"b1": DI}
        for t in (2000.0, 2060.0, 2000.0 + ENGAGE + 10):   # the price dips again
            await _cycle(fake, CLOSED, 3000.0, t)
        assert hw.holds_export_cut()
        assert hw.export_release_recipe()["service"] == "set_zero_power_grid_connection"
        assert store.rec["recipes"] == {"b1": DI}
        await _cycle(fake, OPEN, 0.0, 3000.0)
        await _cycle(fake, OPEN, 0.0, 3000.0 + RELEASE + 1)
        assert hass.calls[-1][1] == "set_di_active_power_scheduling", "the older value last"
        assert store.rec == {"engaged": False}

    async def test_keeping_an_old_adapters_cut_does_not_replace_a_saved_value(self):
        hass = _Hass()
        hass._states[LIMIT] = SimpleNamespace(state="9000", attributes={})
        fake = _live(hass, _engaged({"b1": DI}))
        await _cycle(fake, CLOSED, 3000.0, 0.0)
        gen = _generic(hass, LIMIT)
        await gen.command_limit_export(0.0)                # holds a cut of its own
        fake._keep_export_cut_of("b1", gen)
        assert fake._export_priors_pending == {"b1": DI}

    async def test_a_holder_that_went_back_leaves_the_store(self):
        hass = _Hass()
        store = _engaged({"b1": NUMBER, "b2": DI})
        fake = _live(hass, store, {"b1": _generic(hass, LIMIT)})
        await _cycle(fake, OPEN, 0.0, 1000.0)

        async def _refuse_huawei(domain, service, data, blocking=False, **kw):
            hass.calls.append((domain, service, dict(data), blocking))
            if domain == "huawei_solar":
                raise CloudError("integration not loaded")
            hass._states[data["entity_id"]] = SimpleNamespace(
                state=str(data["value"]), attributes={})
        hass.services.async_call = _refuse_huawei
        await _cycle(fake, OPEN, 0.0, 1000.0 + RELEASE + 1)
        assert hass._states[LIMIT].state == "9000.0"
        assert store.rec["engaged"] is True
        assert store.rec["recipes"] == {"b2": DI}, "b1 went back"
