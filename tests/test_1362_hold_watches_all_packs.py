"""#1362 — A hold was given up because of ONE of two battery packs.

Friday 11.12.2026, 22:00, two packs on one inverter: SEM set the output
select to "Utility" to keep the battery. Seven minutes later it put the
select back and tried no hold for 24 hours: "the battery still gives 127 W".

That was pack 2's own power. Pack 1 was under the line in the same minutes.
One select holds every pack of the entry, so a pack cannot give the house
more than the packs give together. A single pack's power says more than
that: after a load ends two packs level out, and one gives what the other
takes. A pack's discharge now counts only up to the sum of the packs.

Links, each driven for real:

* ``held_pack_w`` — the sum, this pack alone when the view names no other,
  no answer when a pack was not read;
* ``decide_battery`` puts that sum on every pack's decision;
* the hold check, fed by those decisions, keeps the Friday hold and still
  refuses one that both packs ignore;
* ``_run_battery_pipeline`` hands every pack's power to each view.
"""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from custom_components.solar_energy_management.coordinator.actuate_battery import (
    actuate_battery,
)
from custom_components.solar_energy_management.coordinator.battery_adapters.charge_record import (  # noqa: E501
    ForcedChargeRecord,
)
from custom_components.solar_energy_management.coordinator.charger_types import (
    BatteryIntent,
    BatteryPower,
    BatteryRuntime,
    BatteryView,
    FleetContext,
)
from custom_components.solar_energy_management.coordinator.coordinator import (
    SEMCoordinator,
)
from custom_components.solar_energy_management.coordinator.decide_battery import (
    decide_battery,
    held_pack_w,
)
from custom_components.solar_energy_management.coordinator.install_modules import (
    Module, Presence,
)
from custom_components.solar_energy_management.coordinator.sink_verdicts import (
    SinkVerdict,
)
from custom_components.solar_energy_management.tests.test_1362_hold_by_select import (  # noqa: E501
    SBU,
    UTILITY,
    _adapter,
    _Hass,
    _no_dwell,          # noqa: F401 — autouse fixture
    _Store,
    real_numbers,       # noqa: F401 — fixture
)

#: Friday 22:01–22:07 as the log gives it: pack 2 over the 100 W line the
#: whole time, pack 1 under it
FRIDAY = (90.0, -127.0)


def _view(bid, own_w, packs=(), read=True, held=True):
    verdicts = ({"house": SinkVerdict("house", "held", "cheap hour")}
                if held else {})
    return BatteryView(
        runtime=BatteryRuntime(battery_id=bid, last_known_soc=60.0,
                               last_known_w=own_w, power_read=read),
        config={"battery_max_discharge_power": 4000, "battery_mode": "auto"},
        fleet=FleetContext(battery_count=max(1, len(packs))),
        charging_state="idle", ev_charging=False, ev_connected=False,
        home_consumption_w=800.0, scheduler_decision=None,
        sink_verdicts=verdicts, packs_w=tuple(packs))


class TestTheSum:
    def test_a_pack_counts_only_up_to_the_sum(self):
        assert held_pack_w(_view("b2", -127.0, FRIDAY)) == pytest.approx(-37.0)
        assert held_pack_w(_view("b1", 90.0, FRIDAY)) == 90.0

    def test_the_sum_never_makes_a_pack_give_more(self):
        assert held_pack_w(_view("b1", -70.0, (-70.0, -70.0))) == -70.0
        assert held_pack_w(_view("b1", 0.0, (0.0, -800.0))) == 0.0
        assert held_pack_w(_view("b2", -800.0, (0.0, -800.0))) == -800.0

    def test_a_view_that_names_no_other_pack_asks_its_own(self):
        assert held_pack_w(_view("b1", -127.0)) == -127.0
        assert held_pack_w(_view("b1", -127.0, read=False)) is None
        assert held_pack_w(_view("b1", -127.0, FRIDAY, read=False)) is None

    def test_another_pack_not_read_leaves_this_one_on_its_own(self):
        assert held_pack_w(_view("b2", -127.0, (None, -127.0))) == -127.0
        assert held_pack_w(_view("b2", -127.0, (float("nan"), -127.0))) == -127.0

    def test_every_decision_carries_it(self):
        for bid, own, want in (("b1", 90.0, 90.0), ("b2", -127.0, -37.0)):
            d = decide_battery(_view(bid, own, FRIDAY))
            assert d.intent is BatteryIntent.LIMIT_DISCHARGE, d.reason
            assert d.pack_w == pytest.approx(want)


async def _night(clock, hass, readings, cycles=8, step=55):
    """Both packs hold by the one select; ``readings`` is each pack's own
    power, fed through the real decision for ``cycles`` of 55 s."""
    rec = ForcedChargeRecord(_Store())
    packs = {bid: _adapter(hass, bid=bid, battery_hold_record=rec)
             for bid in ("b1", "b2")}
    for _ in range(cycles):
        for (bid, a), own in zip(packs.items(), readings, strict=True):
            await actuate_battery(decide_battery(_view(bid, own, readings)), a)
        clock += step
    return packs


class TestTheHoldCheck:
    async def test_the_friday_hold_is_kept(self, real_numbers):  # noqa: F811
        hass = _Hass()
        packs = await _night(real_numbers, hass, FRIDAY)
        assert hass.read() == UTILITY and hass.writes() == [UTILITY]
        assert all(a.hold_refused is False for a in packs.values())

    async def test_a_hold_both_packs_ignore_is_still_refused(self, real_numbers):  # noqa: F811
        hass = _Hass()
        packs = await _night(real_numbers, hass, (-366.0, -366.0))
        assert hass.read() == SBU
        assert all(a.hold_refused is True for a in packs.values())
        assert any("still gives 366 W" in (a.last_error or "")
                   for a in packs.values())

    async def test_one_pack_that_feeds_the_house_is_still_refused(self, real_numbers):  # noqa: F811
        hass = _Hass()
        packs = await _night(real_numbers, hass, (0.0, -800.0))
        assert hass.read() == SBU and packs["b2"].hold_refused is True

    async def test_two_small_draws_are_kept_as_before(self, real_numbers):  # noqa: F811
        # 70 W each is under the line per pack: the sum adds no refusal
        hass = _Hass()
        packs = await _night(real_numbers, hass, (-70.0, -70.0))
        assert hass.read() == UTILITY
        assert all(a.hold_refused is False for a in packs.values())


class _Stop(Exception):
    """Raised by the patched decide_battery: the views are built."""


async def _views(monkeypatch, power):
    from custom_components.solar_energy_management.coordinator import (
        decide_battery as db,
    )
    seen: list = []
    stub = MagicMock()
    stub.setup_presence = {m: Presence.PRESENT for m in Module}
    stub._observer_mode = False
    stub._battery_charge_scheduler.enabled = False
    stub.config = {}
    stub._vpp_apply_battery_override = lambda pbc: {}
    stub._finish_manual_battery_modes = lambda *a, **k: None

    def _decide(view):
        seen.append(view)
        raise _Stop

    monkeypatch.setattr(db, "decide_battery", _decide)
    with pytest.raises(_Stop):
        await SEMCoordinator._run_battery_pipeline(
            stub, power, SimpleNamespace(), "idle")
    return seen


def _power(b2_read=True):
    return SimpleNamespace(
        batteries={
            "b1": BatteryPower(battery_id="b1", power_w=90.0, soc_pct=9.0,
                               power_read=True),
            "b2": BatteryPower(battery_id="b2", power_w=-127.0, soc_pct=9.0,
                               power_read=b2_read),
        },
        battery_soc=9.0, battery_power=-37.0, battery_soc_known=True,
        battery_soc_unavailable=False, battery_power_unavailable=False,
        battery_power_read=True)


class TestThePipeline:
    async def test_each_view_gets_every_packs_power(self, monkeypatch):
        (view,) = await _views(monkeypatch, _power())
        assert view.packs_w == (90.0, -127.0)
        assert held_pack_w(view) == 90.0

    async def test_a_pack_that_was_not_read_is_none(self, monkeypatch):
        (view,) = await _views(monkeypatch, _power(b2_read=False))
        assert view.packs_w == (90.0, None)
        assert held_pack_w(view) == 90.0

    async def test_one_battery_is_its_own_sum(self, monkeypatch):
        one = SimpleNamespace(
            batteries={}, battery_soc=60.0, battery_power=-127.0,
            battery_soc_known=True, battery_soc_unavailable=False,
            battery_power_unavailable=False, battery_power_read=True)
        (view,) = await _views(monkeypatch, one)
        assert view.packs_w == (-127.0,)
        assert held_pack_w(view) == -127.0
