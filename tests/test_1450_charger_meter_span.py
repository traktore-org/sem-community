"""#1450 — a charger's own meter step, spread over its time, took the house's
grid share.

A charger can buy on its own tariff with its own meter (#812, #1417). Its
meter moves in whole ticks, or HA shows a new value every few minutes, so one
step holds many cycles of use and is spread over that time (#1230): × the
grid's share of the HOUSE over it. Since #1449 a cycle's booking takes the
car's own grid share, but the spread did not. At night the pack covers the
house and the car charges from the grid: the house's grid share is 0, so the
car booked none of its grid kWh on its tariff, and the house cost kept them
at the house rate. Its price and the house rate over the step were weighed
by the house's grid kWh too, which are 0 there.

Now each own meter keeps its own split over time (its use, its grid kWh,
those at its price and at the house rate), summed every cycle it is staged
and stored with the watched flows. A charger's step is spread with its own
share and priced by its own grid kWh. A house load keeps the house's share,
as before.
"""
from __future__ import annotations

import random
from datetime import timedelta
from unittest.mock import patch

import pytest

from custom_components.solar_energy_management.coordinator.device_tariff import (
    DeviceTariffs,
)
from custom_components.solar_energy_management.coordinator.energy_calculator import (
    METER_OWN_LEN,
)
from custom_components.solar_energy_management.coordinator.flow_calculator import (
    FlowCalculator,
)
from custom_components.solar_energy_management.coordinator.types import (
    PowerReadings,
)
from custom_components.solar_energy_management.tests.test_1228_own_meter_outage import (
    _DT, HOUSE, METER, PUMP, T0,
)
from custom_components.solar_energy_management.tests.test_1230_coarse_meter_steps import (
    Meter,
)

CAR = PUMP   # the car's own price (0.20; the house pays 0.30)


class Garage(Meter):
    """A night house with a car on its own tariff and its own meter.

    ``house_w``: the house without the car; ``car_w``: what the car draws
    (W, or a function of the time); ``pack`` / ``sun``: what the home
    battery and the panels put out (W, functions of the time). The flows are
    SEM's own split (``FlowCalculator``). ``seen=False``: the charger's
    power reads 0 W, so its use is inside the house."""

    def __init__(self, *, house_w=500.0, car_w=3700.0, pack=None, sun=None,
                 seen=True, cars=("ev_c1",), **kw):
        self.house_w = house_w
        self.car = car_w if callable(car_w) else (lambda now: car_w)
        self.pack = pack or (lambda now: house_w)
        self.sun = sun or (lambda now: 0.0)
        self.seen = seen
        self.car_grid = 0.0   # the car's grid kWh by SEM's flows
        kw.setdefault("tick", 0.1)
        kw.setdefault("counters", False)
        super().__init__(pumps=cars, **kw)
        for car in self.pumps:
            if car.device_id.startswith("ev_"):
                car.charger_id = car.device_id[3:]
                car.observed_power_w = self._draw
                car.rated_power = 11000.0

    def _draw(self):
        return self.car(self.now) if self.seen else 0.0

    def readings(self):
        car = self.car(self.now)
        sun, pack = self.sun(self.now), self.pack(self.now)
        grid = max(0.0, self.house_w + car - sun - pack)
        p = PowerReadings(solar_power=sun, grid_power=-grid, battery_power=-pack)
        if self.seen:
            p.ev_power = car
            p.ev_power_per_charger = {"c1": car}
        p.calculate_derived()
        return p, grid

    def cycle(self, **_):
        self._show()
        if self.rate is not None:
            self.calc._import_rate = self.rate(self.now)
        if self.own is not None:
            for car in self.pumps:
                car.tariff_rate = self.own(self.now)
        entries = DeviceTariffs(self.hass).cycle(
            self.pumps, self.calc.device_meter_last, self.now)
        self.calc.set_device_tariff_cycle(
            entries, known=[p.device_id for p in self.pumps])
        p, _grid = self.readings()
        flows = FlowCalculator.calculate_power_flows(p)
        with patch(_DT) as dt:
            dt.now.return_value = self.now
            dt.utcnow.return_value = self.now
            dt.as_utc.side_effect = lambda x: x
            self.calc.calculate_energy(p, flows)
        return flows

    def run(self, seconds, *, step=10, **_):
        for _ in range(int(seconds // step)):
            self.now += timedelta(seconds=step)
            p, grid = self.readings()
            self.imp += grid * step / 3.6e6
            car = self.car(self.now)
            for meter in self.meters:
                self.meters[meter] += car * step / 3.6e6
            flows = self.cycle()
            mine = (flows.per_charger or {}).get("c1")
            if mine is not None:
                self.car_grid += mine.grid_to_ev * step / 3.6e6

    def car_kwh(self, did="ev_c1"):
        return self.pump_kwh(did)

    def car_cost(self, did="ev_c1"):
        return self.pump_cost(did)

    def shown_kwh(self):
        return self.shown[METER] - 500.0


def _with_pump(garage, pump):
    """The garage's readings with a pump of ``pump(now)`` W in the house."""
    def readings():
        car = garage.car(garage.now)
        sun, pack = garage.sun(garage.now), garage.pack(garage.now)
        house = garage.house_w + pump(garage.now)
        grid = max(0.0, house + car - sun - pack)
        p = PowerReadings(solar_power=sun, grid_power=-grid, battery_power=-pack)
        p.ev_power = car
        p.ev_power_per_charger = {"c1": car}
        p.calculate_derived()
        return p, grid
    return readings


def _hour(**kw):
    garage = Garage(**kw)
    garage.cycle()
    garage.run(3600)
    return garage


@pytest.mark.unit
class TestTheReportedNight:
    def test_a_car_on_the_grid_beside_a_house_on_the_pack(self):
        # 0 before: the house's grid share over the step is 0
        garage = _hour(tick=0.1)
        assert garage.shown_kwh() > 3.5
        assert garage.car_kwh() == pytest.approx(garage.shown_kwh(), abs=1e-6)

    def test_ticks_of_a_hundredth(self):
        garage = _hour(tick=0.01)
        assert garage.car_kwh() == pytest.approx(3.7, abs=0.011)

    def test_a_meter_shown_every_five_minutes(self):
        garage = _hour(tick=0.001, every=300)
        assert garage.car_kwh() == pytest.approx(3.7, abs=0.002)

    def test_at_the_cars_price_and_each_kwh_once_in_the_house_cost(self):
        garage = _hour(tick=0.1)
        car, grid = garage.car_kwh(), garage.grid_kwh()
        assert car > 3.5
        assert garage.car_cost() == pytest.approx(car * CAR)
        assert garage.import_cost() == pytest.approx(
            (grid - car) * HOUSE + car * CAR, abs=1e-9)


@pytest.mark.unit
class TestTheCarsOwnShare:
    def test_a_pack_carrying_part_of_the_car(self):
        # the pack's 2.0 kW: 0.5 to the house, 1.5 to the car; the car's
        # grid share is 2.2 of 3.7 (the house's is 0)
        garage = _hour(tick=0.01, pack=lambda now: 2000.0)
        assert garage.car_kwh() == pytest.approx(
            garage.shown_kwh() * 2.2 / 3.7, abs=0.002)
        assert garage.car_kwh() == pytest.approx(garage.car_grid, abs=0.011)

    def test_the_sun_carrying_the_house_and_part_of_the_car(self):
        garage = _hour(tick=0.01, pack=lambda now: 0.0, sun=lambda now: 2000.0)
        assert garage.car_kwh() == pytest.approx(
            garage.shown_kwh() * 2.2 / 3.7, abs=0.002)

    def test_the_pack_carrying_it_all_books_none(self):
        garage = _hour(tick=0.1, pack=lambda now: 4200.0)
        assert garage.shown_kwh() > 3.5
        assert garage.car_kwh() == 0.0
        assert garage.import_cost() == pytest.approx(
            garage.grid_kwh() * HOUSE, abs=1e-12)

    def test_a_half_hour_on_the_pack_then_on_the_grid(self):
        def pack(now):
            return 4200.0 if now < T0 + timedelta(minutes=30) else 500.0
        garage = _hour(tick=0.01, pack=pack)
        # the cycle that ends at 30:00 is the first the grid carries
        assert garage.car_kwh() == pytest.approx(
            3.7 * 1810 / 3600, abs=0.011)
        assert garage.car_kwh() == pytest.approx(garage.car_grid, abs=0.011)

    def test_its_share_is_weighed_by_its_own_draw(self):
        # the car draws only in the second half hour, when the pack carries
        # the house and the grid the car; in the first the house is on the
        # grid. The house's share over the step would be about 0.5
        def pack(now):
            return 0.0 if now <= T0 + timedelta(minutes=30) else 500.0

        def car(now):
            return 0.0 if now <= T0 + timedelta(minutes=30) else 3600.0
        garage = _hour(tick=0.001, every=3600, pack=pack, car_w=car)
        garage.run(10)
        assert garage.shown_kwh() == pytest.approx(1.8, abs=0.002)
        assert garage.car_kwh() == pytest.approx(garage.shown_kwh(), abs=1e-6)

    def test_a_charger_its_power_does_not_see_keeps_the_house_share(self):
        # no draw of its own in the flows: its use is inside the house, as
        # the cycle's booking reads it (#1449)
        garage = _hour(tick=0.1, seen=False, pack=lambda now: 0.0)
        assert garage.car_kwh() == pytest.approx(garage.shown_kwh(), abs=1e-6)
        half = _hour(tick=0.1, seen=False, pack=lambda now: 2100.0)
        assert half.car_kwh() == pytest.approx(half.shown_kwh() / 2, abs=1e-6)


@pytest.mark.unit
class TestThePrice:
    def test_its_own_price_over_the_step(self):
        # its rate is 0.10 for 20 min, then 0.40; the house has no grid kWh
        # to weigh it by, so it read the house's 0.30 before
        def own(now):
            return 0.10 if now <= T0 + timedelta(minutes=20) else 0.40
        garage = _hour(tick=0.001, every=1800, own=own)
        assert garage.car_kwh() == pytest.approx(3.7, abs=0.002)
        assert garage.car_cost() == pytest.approx(
            3.7 / 3 * 0.10 + 3.7 * 2 / 3 * 0.40, abs=0.002)

    def test_they_leave_at_the_rate_the_house_booked_them(self):
        def rate(now):
            return 0.30 if now <= T0 + timedelta(minutes=20) else 0.50
        garage = _hour(tick=0.001, every=1800, rate=rate)
        assert garage.car_kwh() == pytest.approx(3.7, abs=0.002)
        # the house keeps only what it drew from the grid: nothing but the
        # first cycle's car (booked before any read could spread it)
        first = 3.7 * 10 / 3600 * 0.30
        assert garage.import_cost() - garage.car_cost() == pytest.approx(
            first, abs=0.001)


@pytest.mark.unit
class TestAHouseLoad:
    def test_a_house_load_keeps_the_houses_share(self):
        # a pump on its own meter, shown once an hour: the house is on the
        # grid while the pump is off, on the pack while it runs. A load's draw
        # may be what SEM believes; the house's use is metered. So its step
        # takes the house's share over the hour (1/6), as before
        def pack(now):
            return 0.0 if now <= T0 + timedelta(minutes=30) else 2500.0

        def pump(now):
            return 0.0 if now <= T0 + timedelta(minutes=30) else 2000.0
        garage = Garage(tick=0.001, every=3600, cars=("heat_pump",),
                        car_w=pump, pack=pack, seen=False)
        garage.pumps[0].observed_power_w = lambda: pump(garage.now)
        garage.cycle()
        garage.run(3600)
        assert garage.shown_kwh() == pytest.approx(1.0, abs=0.002)
        assert garage.car_kwh("heat_pump") == pytest.approx(
            garage.shown_kwh() / 6, abs=0.002)


@pytest.mark.unit
class TestASharedMeter:
    def test_the_pump_on_the_pack_and_the_car_on_the_grid(self):
        # one meter behind a cascade: the pump draws 1 kW, the car 3.7 kW;
        # the pack covers the house and the pump. The car's grid kWh are
        # the meter's, booked on the car (#1449 split by grid use)
        garage = Garage(tick=0.01, cars=("heat_pump", "ev_c1"),
                        pack=lambda now: 1500.0, house_w=1500.0)
        pump = garage.pumps[0]
        pump.tariff_meter = METER
        pump.observed_power_w = lambda: 1000.0
        car = garage.pumps[1]
        car.tariff_meter = METER
        garage.meters = {METER: 500.0}
        garage.shown = {}
        garage.cycle()
        for _ in range(360):
            garage.now += timedelta(seconds=10)
            garage.meters[METER] += 4700.0 * 10 / 3.6e6
            garage.cycle()
        meter = "meter:" + METER
        on_meter = garage.car_kwh() + garage.car_kwh("heat_pump") \
            + garage.car_kwh(meter)
        # the meter showed 4.7 kWh; 3.7 of them from the grid, all the car's
        assert on_meter == pytest.approx(garage.shown_kwh() * 3.7 / 4.7, abs=0.002)
        assert garage.car_kwh() == pytest.approx(on_meter, abs=1e-9)
        assert garage.car_kwh("heat_pump") == 0.0

    def test_an_idle_car_leaves_the_pump_its_houses_share(self):
        # the #1449 cascade: the pump runs while the car stands. The pump's
        # part keeps the house's share, as on a meter of its own
        def pack(now):
            return 0.0 if now <= T0 + timedelta(minutes=30) else 2500.0

        def pump(now):
            return 0.0 if now <= T0 + timedelta(minutes=30) else 2000.0

        def hour(cars):
            garage = Garage(tick=0.001, every=3600, cars=cars, car_w=0.0,
                            pack=pack, house_w=500.0)
            garage.readings = _with_pump(garage, pump)
            for device in garage.pumps:
                device.tariff_meter = METER
            garage.pumps[0].observed_power_w = lambda: pump(garage.now)
            garage.meters = {METER: 500.0}
            garage.shown, garage.shown_at = {}, None
            garage.cycle()
            for _ in range(361):
                garage.now += timedelta(seconds=10)
                garage.meters[METER] += pump(garage.now) * 10 / 3.6e6
                garage.cycle()
            return garage, sum(garage.car_kwh(d) for d in (
                "heat_pump", "ev_c1", "meter:" + METER))
        alone, alone_kwh = hour(("heat_pump",))
        shared, shared_kwh = hour(("heat_pump", "ev_c1"))
        assert alone_kwh == pytest.approx(alone.shown_kwh() / 6, abs=0.002)
        assert shared_kwh == pytest.approx(alone_kwh, abs=1e-9)
        assert shared.car_kwh() == 0.0

    def test_the_car_and_the_pump_each_take_their_share(self):
        # the pump (1 kW) runs in the house, the pack (1 kW) covers two
        # thirds of the house; the car (3.7 kW) is on the grid
        garage = Garage(tick=0.01, cars=("heat_pump", "ev_c1"), house_w=500.0,
                        pack=lambda now: 1000.0)
        garage.readings = _with_pump(garage, lambda now: 1000.0)
        pump, car = garage.pumps
        pump.tariff_meter = car.tariff_meter = METER
        pump.observed_power_w = lambda: 1000.0
        garage.meters = {METER: 500.0}
        garage.shown = {}
        garage.cycle()
        for _ in range(360):
            garage.now += timedelta(seconds=10)
            garage.meters[METER] += 4700.0 * 10 / 3.6e6
            garage.cycle()
        on_meter = sum(garage.car_kwh(d) for d in ("heat_pump", "ev_c1",
                                                    "meter:" + METER))
        # the pump's kWh at the house's share (1/3), the car's all grid
        assert on_meter == pytest.approx(
            garage.shown_kwh() * (1.0 / 3 + 3.7) / 4.7, abs=0.003)
        assert garage.car_kwh("heat_pump") == pytest.approx(
            on_meter * (1.0 / 3) / (1.0 / 3 + 3.7), abs=0.003)


@pytest.mark.unit
class TestTheStore:
    def test_a_short_restart_inside_a_step(self):
        garage = Garage(tick=0.001, every=300)
        garage.cycle()
        garage.run(1790)
        garage.restart()
        garage.down(30, import_kwh=0.0, pump_kwh=3.7 * 30 / 3600)
        garage.cycle()
        garage.run(1780)
        assert garage.car_kwh() == pytest.approx(garage.shown_kwh(), abs=1e-6)
        # HA showed its last value at 55:20 (every 300 s from 30:20)
        assert garage.car_kwh() == pytest.approx(3.7 * 3320 / 3600, abs=0.002)

    def test_the_sums_go_through_the_store(self):
        garage = Garage(tick=0.1)
        garage.cycle()
        garage.run(600)
        state = garage.calc.get_state()
        own = state["meter_watch"]["own"]
        assert set(own) == {"ev_c1"}
        # 61 cycles: the first one books the configured 10 s
        assert own["ev_c1"][0] == pytest.approx(3.7 * 610 / 3600, abs=1e-6)
        assert own["ev_c1"][1] == pytest.approx(own["ev_c1"][0], abs=1e-9)
        assert own["ev_c1"][2] == pytest.approx(own["ev_c1"][1] * CAR, abs=1e-9)
        assert own["ev_c1"][3] == pytest.approx(own["ev_c1"][1] * HOUSE, abs=1e-9)
        assert own["ev_c1"][4] == 0.0   # no house load on its meter
        garage.restart()
        assert garage.calc._meter_own_flow == own
        read = garage.calc.device_meter_last["ev_c1"]
        assert len(read["since_own"]) == METER_OWN_LEN

    def test_a_store_from_before_takes_the_house_share_once(self):
        garage = Garage(tick=0.1)
        garage.cycle()
        garage.run(30)
        state = garage.calc.get_state()
        state["meter_watch"].pop("own")
        for read in state["device_meter_last"].values():
            read.pop("since_own", None)
            read.pop("own_t", None)
        fresh = garage._new()
        fresh.restore_state(state)
        garage.calc = fresh
        assert fresh._meter_own_flow == {}
        before = garage.car_kwh()
        garage.run(3570)
        # the first tick after the update is the house's (0 here), then
        # every tick is the car's again
        assert before == 0.0
        assert garage.car_kwh() == pytest.approx(garage.shown_kwh() - 0.1, abs=1e-6)

    @pytest.mark.parametrize("own", [
        "x", [], None, {"ev_c1": [1.0, 2.0]}, {"ev_c1": [1.0, 0.5, 0.1, 0.1]},
        {"ev_c1": [1.0, "a", 0.0, 0.0, 0.0]},
        {"ev_c1": [1.0, float("nan"), 0.0, 0.0, 0.0]},
        {"ev_c1": [-1.0, 0.0, 0.0, 0.0, 0.0]}, {"ev_c1": [1.0, -0.5, 0.0, 0.0, 0.0]},
        {"ev_c1": [1.0, 0.5, 0.0, 0.0, -2.0]}, {"ev_c1": "1,2,3,4,5"},
    ])
    def test_a_damaged_record_starts_again(self, own):
        garage = Garage(tick=0.1)
        garage.cycle()
        garage.run(60)
        state = garage.calc.get_state()
        token = state["meter_watch"]["token"]
        state["meter_watch"]["own"] = own
        fresh = garage._new()
        fresh.restore_state(state)
        assert fresh._meter_own_flow == {}
        assert fresh._watch_token != token

    def test_negative_prices_are_kept(self):
        # a dynamic tariff can pay for import: the money sums go below 0
        garage = Garage(tick=0.1)
        with patch.object(DeviceTariffs, "booked_price", return_value=-0.05):
            garage.cycle()
            garage.run(600)
            state = garage.calc.get_state()
            assert state["meter_watch"]["own"]["ev_c1"][2] < 0.0
            garage.restart()
            assert garage.calc._meter_own_flow == state["meter_watch"]["own"]
            garage.run(600)
        assert garage.car_kwh() > 1.1
        assert garage.car_cost() == pytest.approx(garage.car_kwh() * -0.05)

    @pytest.mark.parametrize("since", [
        [0.0, 99.0, 0.0, 0.0, 0.0],      # more grid than it used
        [-1.0, 0.0, 0.0, 0.0, 0.0],      # a use below 0
        [0.0, 0.0, 0.0, 0.0, -1.0],      # a house use below 0
        [0.0, 0.0, 0.0, 0.0, 50.0],      # a house use above the sums now
        [0.0, 0.0, 0.0, 0.0],            # a record of another length
        "0,0,0,0,0",
    ])
    def test_a_damaged_read_takes_the_houses_share(self, since):
        garage = Garage(tick=0.001, every=300, pack=lambda now: 0.0)
        garage.cycle()
        garage.run(400)
        garage.calc.device_meter_last["ev_c1"]["since_own"] = since
        garage.run(800)
        # all grid here: the house's share books it whole
        assert garage.car_kwh() == pytest.approx(garage.shown_kwh(), abs=1e-6)

    def test_sums_that_went_back_are_not_read(self):
        # the read a step is spread from holds more than is summed now (a
        # store that lost the sums): the step takes the house's share (all
        # grid here), not none
        garage = Garage(tick=0.001, every=300, pack=lambda now: 0.0)
        garage.cycle()
        garage.run(400)
        garage.calc.device_meter_last["ev_c1"]["since_own"] = [50.0, 49.0, 0.0, 0.0, 0.0]
        garage.run(800)
        assert garage.car_kwh() == pytest.approx(garage.shown_kwh(), abs=1e-6)
        assert garage.car_cost() == pytest.approx(garage.car_kwh() * CAR)


@pytest.mark.unit
def test_oracle_the_car_books_its_grid_kwh_on_its_tariff():
    """Random nights and days: the pack, the sun and the car change every
    few minutes. Each meter books what the car drew from the grid by SEM's
    own flows, less what the meter has not shown yet."""
    rng = random.Random(1450)
    for _case in range(16):
        tick = rng.choice((0.001, 0.01, 0.1))
        every = rng.choice((0, 0, 60, 300))
        plan = [(rng.choice((0.0, 500.0, 1500.0, 3000.0)),
                 rng.choice((0.0, 0.0, 1000.0, 2500.0)),
                 rng.choice((1400.0, 3700.0, 7400.0)))
                for _ in range(12)]

        def at(now, i, plan=plan):
            return plan[min(11, int((now - T0).total_seconds() // 300))][i]
        garage = Garage(tick=tick, every=every, house_w=600.0,
                        pack=lambda now: at(now, 0), sun=lambda now: at(now, 1),
                        car_w=lambda now: at(now, 2))
        garage.cycle()
        garage.run(3600)
        unshown = garage.meters[METER] - garage.shown[METER]
        # what the meter has not shown is missed; a tick's rest moves from
        # one step to the next, and the share with it
        assert garage.car_kwh() <= garage.car_grid + tick + 1e-6
        assert garage.car_kwh() >= garage.car_grid - unshown - tick - 1e-6
        assert garage.car_cost() == pytest.approx(garage.car_kwh() * CAR)
        assert garage.import_cost() == pytest.approx(
            (garage.grid_kwh() - garage.car_kwh()) * HOUSE
            + garage.car_kwh() * CAR, abs=1e-9)
