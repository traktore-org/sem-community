"""(#1362, 28.12.2026) A put-back is done when the battery gives power.

The pure rule (``put_back_watch``) and what the hold does with it, on the
stand-in cloud inverter. The report: the cloud took SEM's "SBU", showed it,
and the inverter stayed in "Utility". SEM dropped its record and said
nothing; the house ran from the grid.
"""
from __future__ import annotations

import pytest

from custom_components.solar_energy_management.coordinator import put_back_watch as pbw
from custom_components.solar_energy_management.coordinator.battery_adapters import (
    hold_select,
)
from custom_components.solar_energy_management.coordinator.charger_types import (
    BatteryIntent,
)
from custom_components.solar_energy_management.coordinator.put_back_watch import (
    Step, Watch,
)

from .cloud_inverter_rig import MODE, SBU, SOLAR, UTILITY, CloudInverter
from .test_1362_cloud_inverter_rig import BACK_WITHIN_S, CYCLE_S, House

HOLD, NORMAL = BatteryIntent.LIMIT_DISCHARGE, BatteryIntent.NORMAL
T0 = 1_800_000_000.0


def _watch(**kw):
    return Watch(UTILITY, SBU, T0, **kw)


class TestTheEffect:
    def test_a_pack_that_gives_is_a_yes(self):
        assert pbw.effect_of(-300.0, None) is True
        assert pbw.effect_of(-pbw.GIVES_W, None) is True

    def test_a_pack_idle_while_the_house_buys_is_a_no(self):
        assert pbw.effect_of(0.0, 90.0) is False

    def test_an_empty_pack_cannot_be_asked(self):
        assert pbw.effect_of(0.0, pbw.EFFECT_MIN_SOC - 1) is None

    @pytest.mark.parametrize("pack_w, idle", [
        (None, None), (0.0, None), (-40.0, None), (500.0, None),
        (float("nan"), float("nan"))])
    def test_no_reading_or_no_need_cannot_be_asked(self, pack_w, idle):
        assert pbw.effect_of(pack_w, idle) is None


class TestTheRule:
    def test_a_select_that_cannot_be_read_decides_nothing(self):
        assert pbw.step(_watch(), None, False, 0.0, T0) == (Step.KEEP, None)

    def test_a_third_option_is_the_users(self):
        assert pbw.step(_watch(), SOLAR, False, 0.0, T0) == (Step.DONE, None)

    def test_the_battery_gives_so_it_is_back(self):
        assert pbw.step(_watch(), SBU, True, 0.0, T0) == (Step.DONE, None)

    def test_no_answer_is_no_reason_to_write(self):
        w = _watch()
        for t in range(0, 23 * 3600, 600):
            assert pbw.step(w, SBU, None, float(t), T0 + t) == (Step.KEEP, None)
        assert pbw.step(w, SBU, None, 0.0, T0 + pbw.WATCH_MAX_S + 1)[0] is Step.DONE

    def test_five_minutes_of_nothing_send_it_again(self):
        w = _watch()
        assert pbw.step(w, SBU, False, 0.0, T0)[0] is Step.KEEP
        assert pbw.step(w, SBU, False, pbw.EFFECT_MISSING_S - 1, T0)[0] is Step.KEEP
        what, why = pbw.step(w, SBU, False, pbw.EFFECT_MISSING_S, T0)
        assert what is Step.SEND and "gives the house nothing" in why

    def test_each_next_one_waits_twice_as_long_for_the_battery(self):
        w, t, sent_at = _watch(), 0.0, []
        while t < 2 * 3600 and not w.left:
            what, _ = pbw.step(w, SBU, False, t, T0 + t)
            if what is Step.SEND:
                pbw.sent(w, t)
                sent_at.append(t)
            t += 10.0
        gaps = [b - a for a, b in zip([0.0] + sent_at, sent_at, strict=False)]
        # the count starts on the cycle after a send (10 s here)
        assert [g - g % 100 for g in gaps] == [300.0, 600.0, 1200.0, 2400.0]

    def test_a_cycle_with_no_answer_keeps_the_count(self):
        w = _watch()
        pbw.step(w, SBU, False, 0.0, T0)
        assert pbw.step(w, SBU, None, 200.0, T0)[0] is Step.KEEP
        assert pbw.step(w, SBU, False, pbw.EFFECT_MISSING_S, T0)[0] is Step.SEND

    def test_the_hold_option_shown_again_goes_out_at_once(self):
        what, why = pbw.step(_watch(), UTILITY, None, 0.0, T0)
        assert what is Step.SEND and "again" in why

    def test_the_waits_double_and_then_it_is_left(self):
        w, t, sent_at = _watch(), 0.0, []
        while t < 3 * 3600:
            what, _ = pbw.step(w, UTILITY, None, t, T0 + t)
            if what is Step.SEND:
                pbw.sent(w, t)
                sent_at.append(t)
            t += 10.0
        gaps = [b - a for a, b in zip(sent_at, sent_at[1:], strict=False)]
        assert gaps[:3] == [60.0, 120.0, 240.0]
        assert w.left is True
        assert gaps[3:] and all(g == pbw.SLOW_WAIT_S for g in gaps[4:])
        assert len(sent_at) <= pbw.MAX_SENDS + 3

    def test_after_a_day_a_left_watch_writes_nothing_and_still_stands(self):
        w = _watch(sent=pbw.MAX_SENDS, left=True)
        late = T0 + pbw.WATCH_MAX_S + 60
        what, why = pbw.step(w, UTILITY, None, 0.0, late)
        assert what is Step.LEFT and "by hand" in why
        assert pbw.step(w, SBU, True, 0.0, late)[0] is Step.DONE

    def test_a_restart_keeps_what_it_needs(self):
        w = _watch(sent=3, left=False)
        assert Watch.from_row(w.row()) == w
        for junk in (None, [], ["a", "b", 1.0], ["", "b", 1.0, 0, False],
                     ["a", "b", True, 0, False], ["a", "b", 1.0, "0", False]):
            assert Watch.from_row(junk) is None


@pytest.fixture
def inv(monkeypatch):
    rig = CloudInverter()
    monkeypatch.setattr(hold_select.time, "monotonic", rig.monotonic)
    monkeypatch.setattr(hold_select.time, "time", rig.epoch)
    return rig


async def _held(house):
    await house.run(HOLD, 4 * 3600)
    assert house.inv.truth[MODE] == UTILITY


class TestTheHoldOnACloudInverter:
    async def test_the_report(self, inv):
        """The cloud takes "SBU" and shows it; the inverter never gets it."""
        house = House(inv)
        await _held(house)
        inv.swallow_until = inv.t + 1800
        await house.run(NORMAL, 600)
        assert not inv.on_battery()
        assert "gives the house nothing" in house.says()
        await house.run(NORMAL, 1800 + BACK_WITHIN_S)
        assert inv.on_battery() and house.says() == ""

    async def test_a_clean_put_back_is_one_write(self, inv):
        house = House(inv)
        await _held(house)
        await house.run(NORMAL, 3 * 3600)
        assert inv.sent().count(SBU) == 1
        assert house.packs[0][1]._hold.record.watch_snapshot() == {}

    async def test_an_empty_battery_is_not_written_to(self, inv):
        """A pack below its cut-off sends nothing for its own reasons."""
        house = House(inv)
        await _held(house)
        inv.soc = 12.0
        await house.run(NORMAL, 6 * 3600)
        assert inv.sent().count(SBU) == 1 and house.says() == ""

    async def test_no_load_no_question(self, inv):
        house = House(inv)
        await _held(house)
        inv.house_w = 0.0
        await house.run(NORMAL, 6 * 3600)
        assert inv.sent().count(SBU) == 1 and house.says() == ""

    async def test_the_users_own_third_option_ends_it(self, inv):
        house = House(inv)
        await _held(house)
        inv.swallow_until = inv.t + 7200
        await house.run(NORMAL, 1000)           # the select shows SBU
        inv.shown[MODE] = inv.truth[MODE] = SOLAR
        n = len(inv.calls)
        await house.run(NORMAL, 3600)
        assert len(inv.calls) == n and house.says() == ""

    async def test_two_packs_send_one_write_not_two(self, inv):
        house = House(inv)
        await _held(house)
        inv.swallow_until = inv.t + 7200
        await house.run(NORMAL, 7200)
        times = [c[0] for c in inv.calls if c[1] == MODE and c[2] == SBU]
        assert len(times) == len(set(times)), "two packs wrote in one cycle"

    async def test_the_next_hold_takes_it_as_sems_and_puts_it_back(self, inv):
        """06:00 put-back lost; 13:00 the next cheap window; 15:00 back."""
        inv.poll_s, inv._next_poll = 1200.0, inv.t + 1200.0
        house = House(inv)
        await _held(house)
        inv.swallow_until = inv.t + 1500
        await house.run(NORMAL, 1500)           # lost; the poll shows Utility
        inv.swallow_until = inv.t + 7 * 3600    # the cloud stays deaf
        await house.run(HOLD, 2 * 3600)         # 13:00: SEM holds again
        inv.swallow_until = 0.0
        await house.run(NORMAL, BACK_WITHIN_S + inv.poll_s)
        assert inv.on_battery(), house.says()

    async def test_a_restart_goes_on_watching(self, inv):
        house = House(inv)
        await _held(house)
        inv.swallow_until = inv.t + 3600
        await house.run(NORMAL, 1100)           # the read rule is met
        house.start()                           # Home Assistant restarts
        await house.run(NORMAL, 3600 + BACK_WITHIN_S)
        assert inv.on_battery(), house.says()

    async def test_a_restart_in_the_put_back_is_watched_too(self, inv):
        house = House(inv)
        await _held(house)
        inv.swallow_until = inv.t + 3600
        await house.cycle(NORMAL)               # sent, shown, not read back
        house.start()
        await house.run(NORMAL, 3600 + BACK_WITHIN_S)
        assert inv.on_battery(), house.says()

    async def test_left_is_said_and_cleared(self, inv):
        house = House(inv)
        await _held(house)
        inv.swallow_until = inv.t + 3 * 3600
        await house.run(NORMAL, 2 * 3600)
        adapter = house.packs[0][1]
        assert adapter.put_back_left == (MODE, SBU, SBU)
        assert "by hand" in house.says()
        await house.run(NORMAL, 3600 + pbw.SLOW_WAIT_S + 2 * CYCLE_S)
        assert inv.on_battery()
        assert adapter.put_back_left is None and house.says() == ""

    async def test_the_diagnostics_show_what_was_sent(self, inv):
        house = House(inv)
        await _held(house)
        inv.swallow_until = inv.t + 1800
        await house.run(NORMAL, 1200)
        record = house.packs[0][1]._hold.record
        assert MODE in record.watch_snapshot()
        rows = record.events.snapshot()
        assert [r["value"] for r in rows if r["what"] == "write"][:2] == [UTILITY, SBU]
        assert any(r.get("result") == "shown, watched" for r in rows)

    async def test_a_hold_the_user_set_is_still_left_alone(self, inv):
        """No hold of SEM's before it: the select is the user's (#1426)."""
        inv.shown[MODE] = inv.truth[MODE] = UTILITY
        house = House(inv)
        await house.run(NORMAL, 3 * 3600)
        assert inv.calls == [] and house.says() == ""
