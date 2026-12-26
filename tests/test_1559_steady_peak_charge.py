"""#1559 — a steady house under a peak limit must not bounce the car to 8 A.

The report (2.4.0-beta.17, one phase, 8–28 A, peak limit 5.5 kW, warning
5.4 kW, load management on): a night charge with a steady house. SEM's
request went 24 A → 8 A → 24 A every few minutes for 90 minutes, with 26–28 A
bursts just before most drops. The measured grid sat at ~24.5 A all night.

Two peak engines judged the same limit with two instruments:

* the 15-minute SLOT guard (#864) sized the car so the clock slot lands ON
  the limit — and, late in a slot that ran under, allowed up to 3× it;
* the load manager (#747) sheds when its 15-minute ROLLING average reaches
  the limit, and its car shed is the minimum current. It lets go as soon as
  the average is back under the limit (the warning band does not clamp).

So the slot guard steered the average onto the shed line, the shed dropped
the car to 8 A, the release handed it back, and so on. The fix keeps every
live offer under ``limit − hysteresis`` while the load manager sheds — the
same number the night plan already sizes against (#638 finding 6).

The simulation below runs the real load manager state machine, the real slot
tracker, the real allowance and the real ``peak_limits`` over two hours, with
the reporter's numbers and two cars: one that follows at once, and one like
the reporter's, which comes down by ~0.7 A a minute and goes up at once.
"""
from __future__ import annotations

from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from custom_components.solar_energy_management.coordinator import (
    coordinator as coordinator_module,
)
from custom_components.solar_energy_management.coordinator.charger_types import (
    ChargerDecision,
    ChargerIntent,
)
from custom_components.solar_energy_management.coordinator.decide import peak_limits
from custom_components.solar_energy_management.coordinator.peak_guard import (
    PeakSlotTracker,
    slot_allowed_import_w,
)
from custom_components.solar_energy_management.features import (
    load_management as lm_module,
)

LIMIT_KW = 5.5
WARNING_KW = 5.4
EMERGENCY_KW = 6.5
HYST_KW = 0.2
HOUSE_W = 350.0
VOLT = 230.0
MIN_A = 8
MAX_A = 28
CAR_MAX_A = 25.0     # the reporter's car never drew more than ~25 A at 28 A
START = datetime(2026, 12, 26, 2, 0, 0)


def _lm(enabled: bool = True, *, limit_kw=LIMIT_KW, warning_kw=WARNING_KW,
        emergency_kw=EMERGENCY_KW, held=()):
    """The real load manager state machine, without hass. ``held``: loads it
    shed for the peak and has not let back yet."""
    lm = lm_module.LoadManagementCoordinator.__new__(
        lm_module.LoadManagementCoordinator)
    lm._enabled = enabled
    lm._peak_samples = []
    lm._consecutive_peak_15min = 0.0
    lm._target_peak_limit = limit_kw
    lm._warning_level = warning_kw
    lm._emergency_level = emergency_kw
    lm._hysteresis = HYST_KW
    lm._peak_unlimited = False
    lm._operator_cap_kw = None
    lm._logged_ladder_repair = False
    lm._devices_shed = list(held)
    lm._phase_shed_ids = {}
    lm._last_state_decision_path = ""
    lm._state = "normal"
    return lm


def _coord(lm):
    coord = coordinator_module.SEMCoordinator.__new__(
        coordinator_module.SEMCoordinator)
    coord.config = {"peak_hysteresis": HYST_KW}
    coord._load_manager = lm
    coord._storage = None
    coord._peak_slot_tracker = PeakSlotTracker()
    return coord


def _cfg(phases=1, min_a=MIN_A, max_a=MAX_A):
    return {"ev_min_current": min_a, "ev_max_current": max_a,
            "ev_phases": phases, "ev_voltage": int(VOLT),
            "peak_hysteresis": HYST_KW}


def _offer(max_a=MAX_A, phases=1):
    # The strategy's own ask, before the peak layers: a night floor at max.
    return ChargerDecision(
        charger_id="ev_charger", mode="min_plus_solar",
        intent=ChargerIntent.CHARGE_AT_AMPS, commanded_amps=max_a,
        budget_w=max_a * VOLT * phases,
        reason="min_plus_solar night: deadline floor")


class _Car:
    def __init__(self, slow_down: bool, car_max_a: float = CAR_MAX_A):
        self.amps = 0.0
        self.slow_down = slow_down
        self.car_max_a = car_max_a

    def step(self, commanded: float, dt_s: float) -> None:
        want = min(float(commanded), self.car_max_a)
        if want >= self.amps or not self.slow_down:
            self.amps = want
        else:
            self.amps = max(want, self.amps - 0.7 * dt_s / 60.0)


def _run_night(monkeypatch, *, cycle_s: float, slow_down: bool,
               enabled: bool = True, minutes: int = 120,
               real_volt: float = VOLT, lm=None, phases: int = 1,
               min_a: int = MIN_A, max_a: int = MAX_A,
               car_max_a: float = CAR_MAX_A):
    """One cycle in the coordinator's order: the allowance from this
    cycle's meter, the charger decision on last cycle's peak state, then
    the load manager's update (step 7.5b runs after the chargers).
    ``real_volt``: what the car really draws per amp; the config says 230."""
    clock = {"now": START}
    monkeypatch.setattr(lm_module.dt_util, "now", lambda *a, **k: clock["now"])
    lm = lm if lm is not None else _lm(enabled)
    coord = _coord(lm)
    car = _Car(slow_down, car_max_a)
    commands: list[tuple[datetime, int]] = []
    grid_seen: list[float] = []
    for i in range(int(minutes * 60 / cycle_s)):
        now = START + timedelta(seconds=i * cycle_s)
        clock["now"] = now
        car_w = car.amps * real_volt * phases
        grid_w = HOUSE_W + car_w
        grid_seen.append(grid_w)
        coordinator_module.SEMCoordinator._compute_peak_slot_allowance(
            coord, SimpleNamespace(grid_import_power=grid_w,
                                   grid_power_unavailable=False))
        view = SimpleNamespace(
            fleet=SimpleNamespace(
                peak_state=lm.get_state() if enabled else "normal",
                peak_slot_allowed_w=coord._peak_slot_allowed_w,
                grid_import_w=grid_w, grid_import_known=True,
                peak_committed_w=0.0, home_w=HOUSE_W,
                battery_forced_grid_w=0.0),
            power=SimpleNamespace(power_w=car_w),
            config=_cfg(phases, min_a, max_a), wpa_table=None)
        out = peak_limits(_offer(max_a, phases), view)
        amps = int(out.commanded_amps) if out.intent in (
            ChargerIntent.CHARGE_AT_AMPS, ChargerIntent.CHARGE_MAX) else 0
        commands.append((now, amps))
        if enabled:
            current_peak = lm._consecutive_peak_15min
            lm._update_peak_tracking(grid_w)
            lm._state = lm._determine_load_management_state(current_peak, 0.0)
        car.step(amps, cycle_s)
    return commands, grid_seen, lm


def _drops_to_min(commands, after: datetime, min_a: int = MIN_A) -> int:
    drops, prev = 0, None
    for t, a in commands:
        if t >= after and a <= min_a and prev is not None and prev > min_a:
            drops += 1
        prev = a
    return drops


@pytest.mark.parametrize("cycle_s", [10.0, 60.0])
@pytest.mark.parametrize("slow_down", [False, True])
def test_a_steady_house_keeps_one_current_all_night(monkeypatch, cycle_s, slow_down):
    commands, grid, _ = _run_night(monkeypatch, cycle_s=cycle_s, slow_down=slow_down)
    warm = START + timedelta(minutes=20)
    assert _drops_to_min(commands, warm) == 0, (
        "the car was dropped to its minimum on a steady house: "
        + ", ".join(f"{t:%H:%M:%S}" for t, a in commands if t >= warm and a == MIN_A)[:300])
    late = [a for t, a in commands if t >= warm]
    # It modulates around one value: a narrow band, not 8 ↔ 24.
    assert max(late) - min(late) <= 2, sorted(set(late))
    assert min(late) > MIN_A + 6, "the car still charges at a real rate"


@pytest.mark.parametrize("cycle_s", [10.0, 60.0])
def test_the_house_stays_under_the_shed_line(monkeypatch, cycle_s):
    """What the fix buys: the meter sits at limit − hysteresis, so the
    load manager's 15-minute average never reaches the limit."""
    commands, grid, _ = _run_night(monkeypatch, cycle_s=cycle_s, slow_down=False)
    n_warm = int(20 * 60 / cycle_s)
    assert max(grid[n_warm:]) <= (LIMIT_KW - HYST_KW) * 1000.0 + 1.0


def test_without_load_management_the_slot_guard_is_as_before(monkeypatch):
    """No shed line to keep away from: the allowance is the slot's own
    arithmetic, the end-of-slot room included (#906 keeps it)."""
    lm = _lm(enabled=False)
    coord = _coord(lm)
    tr = coord._peak_slot_tracker
    t0 = START
    monkeypatch.setattr(lm_module.dt_util, "now", lambda *a, **k: t0 + timedelta(seconds=600))
    for s in range(0, 601, 10):
        tr.update(t0 + timedelta(seconds=s), 2000.0)   # a cold slot
    coordinator_module.SEMCoordinator._compute_peak_slot_allowance(
        coord, SimpleNamespace(grid_import_power=2000.0,
                               grid_power_unavailable=False))
    raw = slot_allowed_import_w(LIMIT_KW, tr.imported_kwh, tr.elapsed_s)
    assert coord._peak_slot_allowed_w == pytest.approx(raw)
    assert coord._peak_slot_allowed_w > LIMIT_KW * 1000.0


def test_with_load_management_a_cold_slot_gives_no_burst(monkeypatch):
    lm = _lm(enabled=True)
    coord = _coord(lm)
    tr = coord._peak_slot_tracker
    t0 = START
    monkeypatch.setattr(lm_module.dt_util, "now", lambda *a, **k: t0 + timedelta(seconds=600))
    for s in range(0, 601, 10):
        tr.update(t0 + timedelta(seconds=s), 2000.0)
    coordinator_module.SEMCoordinator._compute_peak_slot_allowance(
        coord, SimpleNamespace(grid_import_power=2000.0,
                               grid_power_unavailable=False))
    assert coord._peak_slot_allowed_w == pytest.approx((LIMIT_KW - HYST_KW) * 1000.0)


def test_a_hot_slot_still_tightens_below_the_shed_line(monkeypatch):
    """The cap only lowers: a slot that ran over keeps its own, lower
    allowance — the bill's arithmetic still wins when it is tighter."""
    lm = _lm(enabled=True)
    coord = _coord(lm)
    tr = coord._peak_slot_tracker
    t0 = START
    monkeypatch.setattr(lm_module.dt_util, "now", lambda *a, **k: t0 + timedelta(seconds=600))
    for s in range(0, 601, 10):
        tr.update(t0 + timedelta(seconds=s), 7000.0)
    coordinator_module.SEMCoordinator._compute_peak_slot_allowance(
        coord, SimpleNamespace(grid_import_power=7000.0,
                               grid_power_unavailable=False))
    # The slot's budget is the shed line's, so the overspend comes off the
    # rest of the slot: tighter than the limit's own arithmetic.
    raw = slot_allowed_import_w(LIMIT_KW, tr.imported_kwh, tr.elapsed_s)
    aimed = slot_allowed_import_w(LIMIT_KW - HYST_KW, tr.imported_kwh, tr.elapsed_s)
    assert aimed < raw < (LIMIT_KW - HYST_KW) * 1000.0
    assert coord._peak_slot_allowed_w == pytest.approx(aimed)


def test_the_hysteresis_is_the_load_managers_own(monkeypatch):
    lm = _lm(enabled=True)
    lm._hysteresis = 0.5
    coord = _coord(lm)
    coord.config = {"peak_hysteresis": 0.1}     # a stale copy must not win
    monkeypatch.setattr(lm_module.dt_util, "now", lambda *a, **k: START)
    coordinator_module.SEMCoordinator._compute_peak_slot_allowance(
        coord, SimpleNamespace(grid_import_power=0.0,
                               grid_power_unavailable=False))
    assert coord._peak_slot_allowed_w == pytest.approx(5000.0)


class TestOneNumber:
    def test_the_helper(self):
        from custom_components.solar_energy_management.coordinator.peak_guard import (
            below_shed_trigger_w,
        )
        assert below_shed_trigger_w(5500.0, 0.2) == pytest.approx(5300.0)
        assert below_shed_trigger_w(float("inf"), 0.2) == float("inf")
        assert below_shed_trigger_w(0.0, 0.2) == 0.0
        assert below_shed_trigger_w(100.0, 0.2) == 1.0   # never the 0 sentinel
        assert below_shed_trigger_w(5500.0, -1.0) == 5500.0

    def test_plan_and_allowance_share_the_subtraction(self):
        from custom_components.solar_energy_management.coordinator.ev_control import (
            EVControlMixin,
        )
        from .ast_contracts import calls
        assert calls(EVControlMixin._planning_peak_w, "below_shed_trigger_w")
        assert calls(coordinator_module.SEMCoordinator._shed_ceiling_w,
                     "below_shed_trigger_w")
        assert calls(coordinator_module.SEMCoordinator._compute_peak_slot_allowance,
                     "_shed_ceiling_w")


def test_the_peak_hold_says_the_level_it_holds(monkeypatch):
    """The battery hold aims at the warning level. Within the hysteresis
    of the limit (5.4 vs 5.5 − 0.2) the text said "up to 5400 W" while the
    allowance held the meter at 5300."""
    lm = _lm(enabled=True)
    lm._effective_levels = lambda: (WARNING_KW, EMERGENCY_KW)
    coord = _coord(lm)
    assert coordinator_module.SEMCoordinator._peak_hold_target_w(coord) == pytest.approx(5300.0)
    lm._enabled = False
    assert coordinator_module.SEMCoordinator._peak_hold_target_w(coord) == pytest.approx(5400.0)


def test_the_what_if_uses_the_same_allowance():
    """The battery what-if feeds ``decide_battery`` the hour's allowance;
    it must be the number the live cycle hands the pack."""
    from custom_components.solar_energy_management.analytics.simulation.battery_sim import (
        SimParams,
        _allowed_w,
    )
    on = SimParams.from_config({"target_peak_limit": LIMIT_KW,
                                "load_management_enabled": True,
                                "peak_hysteresis": HYST_KW})
    assert _allowed_w(on) == pytest.approx((LIMIT_KW - HYST_KW) * 1000.0)
    off = SimParams.from_config({"target_peak_limit": LIMIT_KW})
    assert _allowed_w(off) == pytest.approx(LIMIT_KW * 1000.0)
    assert _allowed_w(SimParams.from_config({})) is None


def _rolling_max(grid, cycle_s, after_s):
    win = int(900 / cycle_s)
    start = int(after_s / cycle_s)
    return max(sum(grid[i - win:i]) / win for i in range(max(win, start), len(grid) + 1))


@pytest.mark.parametrize("cycle_s", [10.0, 60.0])
@pytest.mark.parametrize("real_volt", [240.0, 245.0])
def test_a_car_that_draws_more_than_its_amps_say(monkeypatch, cycle_s, real_volt):
    """Review: amps are sized at 230 V; on a 240 V grid the car draws 4 %
    more. A cap alone would leave the meter on the limit again; the slot's
    own budget at the shed line takes the overspend off the slot's rest."""
    commands, grid, _ = _run_night(monkeypatch, cycle_s=cycle_s,
                                   slow_down=False, real_volt=real_volt)
    warm = START + timedelta(minutes=20)
    assert _drops_to_min(commands, warm) == 0
    # Under the shed line, so no shed; at 245 V and 60 s cycles the whole
    # amps leave it only a few watts under (class 224, left open).
    assert _rolling_max(grid, cycle_s, 20 * 60) < LIMIT_KW * 1000.0


@pytest.mark.parametrize("slow_down", [False, True])
def test_loads_held_shed_keep_the_car_under_the_warning_level(monkeypatch, slow_down):
    """Review: with loads still shed, the load manager stays in SHEDDING
    from its warning level up. The default ladder (limit 5.0, warning 4.5,
    hysteresis 0.2) put the old cap (4.8 kW) inside that band."""
    lm = _lm(True, limit_kw=5.0, warning_kw=4.5, emergency_kw=6.0,
             held=("energy_dashboard_kettle",))
    commands, grid, lm = _run_night(monkeypatch, cycle_s=10.0,
                                    slow_down=slow_down, lm=lm)
    warm = START + timedelta(minutes=20)
    assert _drops_to_min(commands, warm) == 0
    assert _rolling_max(grid, 10.0, 20 * 60) < 4500.0
    assert lm.get_state() == "normal"   # so it may let the kettle back


def test_a_load_held_for_a_phase_does_not_lower_the_line(monkeypatch):
    """(#1048) A load taken for a phase is the phase guard's; the peak
    state ignores it, and so does the line."""
    lm = _lm(True, held=("pump",))
    lm._phase_shed_ids = {"pump": "L1"}
    coord = _coord(lm)
    assert coordinator_module.SEMCoordinator._shed_ceiling_w(
        coord, LIMIT_KW) == pytest.approx((LIMIT_KW - HYST_KW) * 1000.0)
    lm._phase_shed_ids = {}
    assert coordinator_module.SEMCoordinator._shed_ceiling_w(
        coord, LIMIT_KW) == pytest.approx((WARNING_KW - HYST_KW) * 1000.0)


@pytest.mark.parametrize("bad", ["abc", float("nan"), [1]])
def test_a_hysteresis_that_is_not_a_number_is_the_default(monkeypatch, bad, caplog):
    """Review: the guard never read the hysteresis before; a bad value
    (``set_option`` writes anything) must not switch it off."""
    lm = _lm(True)
    lm._hysteresis = bad
    coord = _coord(lm)
    monkeypatch.setattr(lm_module.dt_util, "now", lambda *a, **k: START)
    coordinator_module.SEMCoordinator._compute_peak_slot_allowance(
        coord, SimpleNamespace(grid_import_power=0.0,
                               grid_power_unavailable=False))
    assert coord._peak_slot_allowed_w == pytest.approx((LIMIT_KW - 0.2) * 1000.0)
    assert not [r for r in caplog.records if "FAILED" in r.getMessage()]


async def test_switched_off_the_state_does_not_stay_shedding():
    """Review: off at runtime, nothing updates the state again, and the
    car's clamp reads it every cycle — SHEDDING held the car at 8 A."""
    lm = _lm(True)
    lm._state = "shedding"
    lm._ledger = SimpleNamespace(records={})
    await lm.async_sync_enabled(False)
    assert lm.get_state() == "normal"


_NAMEPLATE = (
    "#846: a measured W/A may only lower the prediction, never raise it "
    "above nameplate. 15 A really buys 11.15 kW here, over the 11 kW limit "
    "itself; each slot's budget pulls it back only late in the slot, and "
    "at 60 s cycles a window across two slots still reaches the limit.")


@pytest.mark.parametrize("cycle_s", [
    10.0, pytest.param(60.0, marks=pytest.mark.xfail(strict=True, reason=_NAMEPLATE))])
@pytest.mark.parametrize("slow_down", [False, True])
def test_a_three_phase_car_on_a_240_v_grid(monkeypatch, cycle_s, slow_down):
    """Review: three phases at 240 V, sized at 230 V, draw ~450 W more than
    predicted — more than the 200 W band. A cap alone left the meter over
    the limit (all four cases fail on it); the slot's budget at the shed
    line pulls it back at 10 s cycles."""
    lm = _lm(True, limit_kw=11.0, warning_kw=10.0, emergency_kw=13.0)
    commands, grid, _ = _run_night(
        monkeypatch, cycle_s=cycle_s, slow_down=slow_down, real_volt=240.0,
        lm=lm, phases=3, min_a=6, max_a=16, car_max_a=16.0)
    warm = START + timedelta(minutes=20)
    assert _drops_to_min(commands, warm, min_a=6) == 0, sorted(
        {a for t, a in commands if t >= warm})
    assert _rolling_max(grid, cycle_s, 20 * 60) < 11000.0
