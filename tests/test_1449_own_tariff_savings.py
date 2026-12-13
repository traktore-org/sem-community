"""#1449 — the savings rows valued an own-tariff device's kWh at the house price.

A device can buy on its own tariff (#812, #1417): a heat pump or a charger on
a cheaper second meter. Its grid kWh are priced at its own rate. The savings
rows did not ask: ``cost_savings`` (and the #1077 self-consumption value)
took every solar kWh used in the house at the house rate, and
``cost_batt_savings`` every battery kWh. Solar used by a heat pump on 0.20
counted as saving 0.339 when the house paid 0.339, so the yearly savings,
the payback time and the battery savings read too high.

The fix: one split of each own-tariff device's use this cycle by where it
came from (``device_tariff.use_sources``: a load in the house shares the
house's sources, a charger its own slice of the EV flows). The import
booking reads its grid part, the savings its solar and battery parts, each
at the device's price. So every kWh the device used is in exactly one of
the three, at one price.

The same split fixed the import booking for a charger: its grid part was
the HOUSE's grid share, so a car on the grid beside a house on the battery
booked no kWh on its own tariff.
"""
from __future__ import annotations

import random
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from custom_components.solar_energy_management.coordinator.device_tariff import (
    DeviceCycle, DeviceTariffs, apply_tariff, use_sources,
)
from custom_components.solar_energy_management.coordinator.energy_calculator import (
    VALUE_SELF_CONSUMPTION, EnergyCalculator,
)
from custom_components.solar_energy_management.coordinator.flow_calculator import (
    FlowCalculator,
)
from custom_components.solar_energy_management.coordinator.types import (
    PowerReadings,
)

from .test_812_device_tariff import T_NOON

HOUSE = 0.339
OWN = 0.20
EXPORT = 0.08
DAY = T_NOON.date()
_CALC_DT = ("custom_components.solar_energy_management.coordinator."
            "energy_calculator.dt_util")


def _calc(rate=HOUSE, value_layer=False):
    calc = EnergyCalculator({"update_interval": 3600}, MagicMock())
    calc._import_rate = rate
    calc._export_rate = EXPORT
    calc._value_layer_on = value_layer
    return calc


def _power(*, solar=0.0, grid=0.0, battery=0.0, chargers=None):
    """Readings in W. ``grid`` > 0 = import, ``battery`` > 0 = discharge.
    The house is what the balance leaves."""
    p = PowerReadings(solar_power=solar, grid_power=-grid, battery_power=-battery)
    chargers = dict(chargers or {})
    p.ev_power = sum(chargers.values())
    if chargers:
        p.ev_power_per_charger = chargers
    p.calculate_derived()
    return p


def _cycle(calc, power, entries=()):
    """One real ``calculate_energy`` hour on the real flow split."""
    flows = FlowCalculator.calculate_power_flows(power)
    calc.set_device_tariff_cycle(list(entries))
    with patch(_CALC_DT) as dt:
        dt.now.return_value = T_NOON
        calc.calculate_energy(power, flows)
    return flows


def _cost(calc, key):
    return calc._daily_cost_accumulators.get(f"{key}_{DAY}", 0.0)


def _pump(watts, price=OWN):
    return DeviceCycle("heat_pump", power_w=watts, price=price)


def _car(watts, cid="c1", price=OWN):
    return DeviceCycle(f"ev_{cid}", power_w=watts, price=price,
                       chargers=((f"ev_{cid}", cid),))


@pytest.mark.unit
class TestSolarSavings:
    def test_solar_used_by_an_own_tariff_load_saves_its_own_price(self):
        # the house uses 2 kW, all of it from the sun; the pump's 1 kW is on 0.20
        calc = _calc()
        _cycle(calc, _power(solar=2000.0), [_pump(1000.0)])
        assert _cost(calc, "cost_savings") == pytest.approx(1 * HOUSE + 1 * OWN)

    def test_no_own_tariff_is_the_house_price_as_before(self):
        calc = _calc()
        _cycle(calc, _power(solar=2000.0))
        assert _cost(calc, "cost_savings") == pytest.approx(2 * HOUSE)

    def test_an_unreadable_own_price_is_the_house_price(self):
        calc = _calc()
        _cycle(calc, _power(solar=2000.0), [_pump(1000.0, price=None)])
        assert _cost(calc, "cost_savings") == pytest.approx(2 * HOUSE)

    def test_only_the_suns_share_of_its_use(self):
        # the house: 1 kW sun + 1 kW grid; the pump used half of each
        calc = _calc()
        _cycle(calc, _power(solar=1000.0, grid=1000.0), [_pump(1000.0)])
        assert _cost(calc, "cost_savings") == pytest.approx(0.5 * HOUSE + 0.5 * OWN)
        # …and its grid half is booked at its price, as before
        assert calc.get_device_tariff("heat_pump", DAY)["daily_grid_kwh"] == \
            pytest.approx(0.5)

    def test_the_self_consumption_value_takes_the_same_price(self):
        calc = _calc(value_layer=True)
        _cycle(calc, _power(solar=2000.0), [_pump(1000.0)])
        assert _cost(calc, VALUE_SELF_CONSUMPTION) == pytest.approx(
            1 * (HOUSE - EXPORT) + 1 * (OWN - EXPORT))

    def test_a_draw_above_the_house_is_cut_to_the_house(self):
        # SEM's belief of the pump (3 kW) is more than the house used (2 kW)
        calc = _calc()
        _cycle(calc, _power(solar=2000.0), [_pump(3000.0)])
        assert _cost(calc, "cost_savings") == pytest.approx(2 * OWN)

    def test_a_shared_meter_prices_each_member_at_its_one_price(self):
        calc = _calc()
        meter = DeviceCycle("meter:sensor.m", power_w=1500.0, meter=True,
                            price=OWN, members=(("heat_pump", 1000.0), ("boiler", 500.0)))
        _cycle(calc, _power(solar=2000.0), [meter])
        assert _cost(calc, "cost_savings") == pytest.approx(0.5 * HOUSE + 1.5 * OWN)


@pytest.mark.unit
class TestBatterySavings:
    def test_battery_used_by_an_own_tariff_load_saves_its_own_price(self):
        # night: the pack covers the house's 2 kW; the pump's 1 kW is on 0.20.
        # SEM never saw the pack fill, so a kWh keeps the full price it saves.
        calc = _calc()
        _cycle(calc, _power(battery=2000.0), [_pump(1000.0)])
        assert _cost(calc, "cost_batt_savings") == pytest.approx(1 * HOUSE + 1 * OWN)
        assert _cost(calc, "cost_savings") == pytest.approx(0.0)

    def test_no_own_tariff_is_the_house_price_as_before(self):
        calc = _calc()
        _cycle(calc, _power(battery=2000.0))
        assert _cost(calc, "cost_batt_savings") == pytest.approx(2 * HOUSE)

    def test_a_grid_filled_pack_still_takes_off_what_it_cost(self):
        # 2 kWh bought at 0.10 earlier; a kWh to the pump saves 0.20 − 0.10
        calc = _calc()
        calc._battery_provenance.charge("fleet", 0.0, 2.0, 0.10)
        _cycle(calc, _power(battery=2000.0), [_pump(1000.0)])
        assert _cost(calc, "cost_batt_savings") == pytest.approx(
            (HOUSE - 0.10) + (OWN - 0.10))


@pytest.mark.unit
class TestACharger:
    def test_a_car_on_the_sun_saves_its_own_price(self):
        # 1 kW house + 3 kW car, 4 kW sun
        calc = _calc()
        _cycle(calc, _power(solar=4000.0, chargers={"c1": 3000.0}), [_car(3000.0)])
        assert _cost(calc, "cost_savings") == pytest.approx(1 * HOUSE + 3 * OWN)

    def test_a_car_on_the_grid_takes_no_solar_of_the_house(self):
        # the sun covers the 1 kW house, the 7 kW car is all grid: its kWh
        # saved nothing, so the house's solar keeps the house price
        calc = _calc()
        _cycle(calc, _power(solar=1000.0, grid=7000.0, chargers={"c1": 7000.0}),
               [_car(7000.0)])
        assert _cost(calc, "cost_savings") == pytest.approx(1 * HOUSE)

    def test_a_car_on_the_grid_books_its_kwh_on_its_tariff(self):
        # night: the pack covers the 1 kW house, the 7 kW car is on the grid.
        # Its grid part was the HOUSE's share (0 here): no kWh on its tariff
        calc = _calc()
        _cycle(calc, _power(battery=1000.0, grid=7000.0, chargers={"c1": 7000.0}),
               [_car(7000.0)])
        assert calc.get_device_tariff("ev_c1", DAY) == {
            "daily_grid_kwh": pytest.approx(7.0), "daily_cost": pytest.approx(7 * OWN)}
        assert _cost(calc, "cost_import") == pytest.approx(7 * OWN)
        # the car used none of the pack: its kWh saved the house price
        assert _cost(calc, "cost_batt_savings") == pytest.approx(1 * HOUSE)

    def test_the_car_takes_the_sun_the_house_left(self):
        # the sun serves the 2 kW house first; the 3 kW car gets the last
        # 1 kW of it and 2 kW of grid
        calc = _calc()
        _cycle(calc, _power(solar=3000.0, grid=2000.0, chargers={"c1": 3000.0}),
               [_car(3000.0)])
        assert calc.get_device_tariff("ev_c1", DAY)["daily_grid_kwh"] == \
            pytest.approx(2.0)
        assert _cost(calc, "cost_import") == pytest.approx(2 * OWN)
        assert _cost(calc, "cost_savings") == pytest.approx(2 * HOUSE + 1 * OWN)

    def test_each_charger_reads_its_own_slice(self):
        # car 1 (first) takes the sun, car 2 the grid; only car 2 is own-tariff
        calc = _calc()
        p = _power(solar=3000.0, grid=3000.0, chargers={"c1": 3000.0, "c2": 3000.0})
        p.ev_priority_per_charger = {"c1": 1, "c2": 2}
        flows = _cycle(calc, p, [_car(3000.0, cid="c2")])
        assert flows.per_charger["c2"].grid_to_ev == pytest.approx(3000.0)
        assert calc.get_device_tariff("ev_c2", DAY)["daily_grid_kwh"] == \
            pytest.approx(3.0)
        assert _cost(calc, "cost_savings") == pytest.approx(3 * HOUSE)

    def test_with_no_slice_per_charger_the_chargers_share_the_ev_flows(self):
        # two own-tariff cars each read 5 kW, but the EV flows hold 5 kW in
        # all and no slice per charger: together they take those 5 kW once
        calc = _calc()
        p = PowerReadings(solar_power=5000.0)
        p.ev_power = 5000.0
        p.calculate_derived()
        flows = _cycle(calc, p, [_car(5000.0, cid="c1"), _car(5000.0, cid="c2")])
        assert not flows.per_charger and flows.solar_to_ev == pytest.approx(5000.0)
        assert _cost(calc, "cost_savings") == pytest.approx(5 * OWN)

    def test_a_shared_meter_with_a_car_and_a_pump(self):
        # Messkonzept 12: pump (house, 1 kW on the pack) and car (7 kW on the
        # grid) behind one meter: the meter's 8 kWh hold 7 kWh of grid
        calc = _calc()
        meter = DeviceCycle("meter:sensor.m", power_w=8000.0, meter=True,
                            meter_kwh=8.0, price=OWN,
                            members=(("heat_pump", 1000.0), ("ev_c1", 7000.0)),
                            chargers=(("ev_c1", "c1"),))
        _cycle(calc, _power(battery=1000.0, grid=7000.0, chargers={"c1": 7000.0}),
               [meter])
        assert _cost(calc, "cost_import") == pytest.approx(7 * OWN)
        assert _cost(calc, "cost_batt_savings") == pytest.approx(1 * OWN)


@pytest.mark.unit
class TestTheReviewCases:
    def test_a_shared_meter_gives_each_member_its_own_grid_kwh(self):
        # pump on the pack, car on the grid, one meter: the car's 7 kWh are
        # the car's — split by grid use, not by use
        calc = _calc()
        meter = DeviceCycle("meter:sensor.m", power_w=8000.0, meter=True,
                            meter_kwh=8.0, price=OWN,
                            members=(("heat_pump", 1000.0), ("ev_c1", 7000.0)),
                            chargers=(("ev_c1", "c1"),))
        _cycle(calc, _power(battery=1000.0, grid=7000.0, chargers={"c1": 7000.0}),
               [meter])
        rows = calc._daily_accumulators
        assert rows.get(f"device_tariff_kwh:heat_pump_{DAY}", 0.0) == pytest.approx(0.0)
        assert rows.get(f"device_tariff_kwh:ev_c1_{DAY}", 0.0) == pytest.approx(7.0)

    def test_sums_saved_before_the_update_split_by_grid_use_after_it(self):
        # the saved sums hold use only; the grid use beside them starts at 0.
        # Only what each added since the last read splits the step
        calc = _calc()
        mid = "meter:sensor.m"
        calc.meter_members_cum = {mid: {"heat_pump": 50.0, "ev_c1": 10.0}}
        meter = DeviceCycle(mid, power_w=8000.0, meter=True, meter_kwh=8.0,
                            price=OWN,
                            members=(("heat_pump", 1000.0), ("ev_c1", 7000.0)),
                            chargers=(("ev_c1", "c1"),))
        _cycle(calc, _power(battery=1000.0, grid=7000.0, chargers={"c1": 7000.0}),
               [meter])
        rows = calc._daily_accumulators
        assert rows.get(f"device_tariff_kwh:heat_pump_{DAY}", 0.0) == pytest.approx(0.0)
        assert rows.get(f"device_tariff_kwh:ev_c1_{DAY}", 0.0) == pytest.approx(7.0)
        assert calc.meter_members_cum[mid] == pytest.approx(
            {"heat_pump": 51.0, "ev_c1": 17.0, "grid_use:ev_c1": 7.0})

    def test_a_span_with_no_grid_use_splits_by_use_as_before(self):
        # the review case: a house-only meter that reports every 300 s. Its
        # members ran on the sun; the house drew from the grid after they
        # stopped. The span's step is still theirs, split by use
        calc = _calc()
        mid = "meter:sensor.m"
        calc.meter_members_cum = {mid: {"heat_pump": 2.0, "boiler": 1.0}}
        weights = calc._member_weights(mid, {"heat_pump": 0.0, "boiler": 0.0})
        assert weights == pytest.approx({"heat_pump": 2.0, "boiler": 1.0})
        calc.meter_members_cum[mid]["grid_use:heat_pump"] = 0.5
        assert calc._member_weights(mid, {}) == pytest.approx(
            {"heat_pump": 0.5, "boiler": 0.0})

    def test_a_restart_keeps_the_grid_use(self):
        calc = _calc()
        calc.meter_members_cum = {"meter:sensor.m": {"ev_c1": 7.0,
                                                     "grid_use:ev_c1": 7.0}}
        fresh = _calc()
        fresh.restore_state(calc.get_state())
        assert fresh.meter_members_cum == calc.meter_members_cum

    def test_a_car_reading_more_than_its_slice_books_only_its_slice(self):
        # the car reads 11 kW, its slice is 7 kW of grid; the house's 1 kW of
        # grid stays at the house price
        calc = _calc()
        _cycle(calc, _power(grid=8000.0, chargers={"c1": 7000.0}), [_car(11000.0)])
        assert calc.get_device_tariff("ev_c1", DAY)["daily_grid_kwh"] == \
            pytest.approx(7.0)
        assert _cost(calc, "cost_import") == pytest.approx(7 * OWN + 1 * HOUSE)

    def test_a_house_load_keeps_the_house_share_to_the_last_bit(self):
        calc = _calc()
        p = _power(solar=1000.0, grid=2000.0)          # share 2/3
        share = 2000.0 / 3000.0
        _cycle(calc, p, [_pump(1234.5)])
        assert calc._daily_accumulators[f"device_tariff_kwh:heat_pump_{DAY}"] == \
            1234.5 * 1.0 / 1000.0 * share

    def test_the_battery_part_takes_at_most_what_the_row_counts(self):
        calc = _calc()
        calc._own_use_now = [(OWN, {"solar": 0.0, "battery": 2.0})]
        assert calc._own_shift("battery", 0.5) == pytest.approx(0.5 * (OWN - HOUSE))
        assert calc._own_shift("battery", 9.0) == pytest.approx(2.0 * (OWN - HOUSE))
        assert calc._own_shift("solar", 9.0) == 0.0

    def test_a_pack_sale_is_no_saving_of_the_pump(self):
        # the pack sends 1 kW to the house (the pump) and sells 1 kW
        calc = _calc()
        p = PowerReadings(solar_power=0.0, grid_power=1000.0, battery_power=-2000.0)
        p.calculate_derived()
        _cycle(calc, p, [_pump(1000.0)])
        assert _cost(calc, "cost_batt_savings") == pytest.approx(1 * OWN)

    def test_a_charger_with_no_slice_of_its_own_is_in_the_house(self):
        # car 2 has no power sensor: not in the EV sum, so inside the house
        calc = _calc()
        _cycle(calc, _power(solar=4000.0, chargers={"c1": 1000.0}),
               [_car(2000.0, cid="c2")])
        assert _cost(calc, "cost_savings") == pytest.approx(2 * HOUSE + 2 * OWN)

    def test_a_charger_with_no_ev_flows_at_all_is_in_the_house(self):
        calc = _calc()
        _cycle(calc, _power(solar=3000.0), [_car(2000.0)])
        assert _cost(calc, "cost_savings") == pytest.approx(1 * HOUSE + 2 * OWN)


@pytest.mark.unit
class TestEveryKwhOnce:
    """The oracle: each kWh an own-tariff load used is in exactly one of its
    grid booking, the solar savings or the battery savings — at its price.
    Read from the outside: the same hour once at the house price and once at
    its own; each row moves by (own − house) × the kWh it holds."""

    @staticmethod
    def _rows(power, entry):
        calc = _calc()
        _cycle(calc, power, [entry])
        did = entry.device_id
        # the raw rows: the published figures are rounded
        return (calc._daily_accumulators.get(f"device_tariff_kwh:{did}_{DAY}", 0.0),
                _cost(calc, "cost_savings"), _cost(calc, "cost_batt_savings"))

    @pytest.mark.parametrize("seed", range(40))
    def test_the_three_parts_add_up_to_its_use(self, seed):
        rng = random.Random(seed)
        solar, grid, battery = (rng.choice([0.0, rng.uniform(100, 5000)])
                                for _ in range(3))
        if solar + grid + battery < 500:
            solar = 2000.0
        car = rng.random() < 0.5
        chargers = {"c1": (solar + grid + battery) * rng.uniform(0.2, 0.8)} if car else None
        power = _power(solar=solar, grid=grid, battery=battery, chargers=chargers)
        dest_w = chargers["c1"] if car else power.home_consumption_power
        watts = dest_w * rng.uniform(0.1, 1.0)
        own = _car(watts) if car else _pump(watts)
        same = _car(watts, price=HOUSE) if car else _pump(watts, price=HOUSE)
        g_own, s_own, b_own = self._rows(power, own)
        g_same, s_same, b_same = self._rows(power, same)
        assert g_own == pytest.approx(g_same, abs=1e-9)   # the price moves no kWh
        solar_kwh = (s_own - s_same) / (OWN - HOUSE)
        battery_kwh = (b_own - b_same) / (OWN - HOUSE)
        assert solar_kwh >= -1e-9 and battery_kwh >= -1e-9
        assert g_own + solar_kwh + battery_kwh == pytest.approx(watts / 1000.0, rel=1e-3)


    @pytest.mark.parametrize("seed", range(40))
    def test_a_pump_and_a_car_together_each_kwh_once(self, seed):
        # both on one price; each may read more than its place drew
        rng = random.Random(1000 + seed)
        solar, grid, battery = (rng.choice([0.0, rng.uniform(100, 6000)])
                                for _ in range(3))
        if solar + grid + battery < 1000:
            grid = 3000.0
        car_w = (solar + grid + battery) * rng.uniform(0.2, 0.8)
        power = _power(solar=solar, grid=grid, battery=battery,
                       chargers={"c1": car_w})
        house_w = power.home_consumption_power
        pump_read = house_w * rng.uniform(0.2, 1.5)
        car_read = car_w * rng.uniform(0.5, 1.5)

        def rows(price):
            calc = _calc()
            flows = _cycle(calc, power, [_pump(pump_read, price=price),
                                         _car(car_read, price=price)])
            acc = calc._daily_accumulators
            g = (acc.get(f"device_tariff_kwh:heat_pump_{DAY}", 0.0)
                 + acc.get(f"device_tariff_kwh:ev_c1_{DAY}", 0.0))
            return g, _cost(calc, "cost_savings"), _cost(calc, "cost_batt_savings"), flows

        g_own, s_own, b_own, flows = rows(OWN)
        g_same, s_same, b_same, _ = rows(HOUSE)
        assert g_own == pytest.approx(g_same, abs=1e-9)
        solar_kwh = (s_own - s_same) / (OWN - HOUSE)
        battery_kwh = (b_own - b_same) / (OWN - HOUSE)
        assert solar_kwh <= (flows.solar_to_home + flows.solar_to_ev) / 1000.0 + 1e-6
        assert battery_kwh <= (flows.battery_to_home + flows.battery_to_ev) / 1000.0 + 1e-6
        used = (min(pump_read, house_w) + min(car_read, car_w)) / 1000.0
        assert g_own + solar_kwh + battery_kwh == pytest.approx(used, rel=1e-3)


@pytest.mark.unit
class TestTheSplit:
    def test_a_load_shares_the_house(self):
        p = _power(solar=1000.0, grid=500.0, battery=500.0)
        flows = FlowCalculator.calculate_power_flows(p)
        draw, shares = use_sources(p, flows)
        assert draw == pytest.approx(2000.0)
        assert shares == pytest.approx({"grid": 0.25, "solar": 0.5, "battery": 0.25})

    def test_a_charger_reads_its_slice(self):
        p = _power(solar=1000.0, grid=3000.0, chargers={"c1": 3000.0})
        flows = FlowCalculator.calculate_power_flows(p)
        draw, shares = use_sources(p, flows, "c1")
        assert draw == pytest.approx(3000.0)
        assert shares == pytest.approx({"grid": 1.0, "solar": 0.0, "battery": 0.0})

    def test_no_flows_is_no_split(self):
        draw, shares = use_sources(_power(solar=1000.0), None)
        assert draw == 0.0 and not any(shares.values())

    def test_the_cycle_names_a_charger(self):
        car = SimpleNamespace(device_id="ev_c1", name="car", charger_id="c1",
                              rated_power=11000.0, tariff_rate=0.0,
                              tariff_entity="", tariff_meter="")
        car.get_current_consumption = lambda: 2000.0
        pump = SimpleNamespace(device_id="heat_pump", name="pump",
                               rated_power=3000.0, tariff_rate=0.0,
                               tariff_entity="", tariff_meter="")
        pump.get_current_consumption = lambda: 1000.0
        for d in (car, pump):
            apply_tariff(d, {"tariff_rate": OWN})
        out = {e.device_id: e for e in DeviceTariffs(MagicMock()).cycle(
            [car, pump], {}, T_NOON)}
        assert out["ev_c1"].chargers == (("ev_c1", "c1"),)
        assert out["heat_pump"].chargers == ()


# ── the real setup: a charger's entry names its charger ──────────────────

@pytest.mark.asyncio
async def test_a_real_setup_stages_a_charger_with_its_charger_id(
    sem_real_hass, sem_multi_wallbox_config_entry,
):
    """Setup sets the charger id on the registered device; the cycle staged
    for the booking carries it, the key of the charger's slice of the EV
    flows. Without it the charger would read the house's sources."""
    from custom_components.solar_energy_management.tests.ha_plugin import MockConfigEntry

    from .test_services_real import _seed_sem_input_sensors, _setup_sem

    h = sem_real_hass
    _seed_sem_input_sensors(h)
    for side in ("left", "right"):
        h.states.async_set(f"sensor.test_wb_{side}_charging_power", "0",
                           {"unit_of_measurement": "W"})
        h.states.async_set(f"number.test_wb_{side}_max_current", "0",
                           {"unit_of_measurement": "A"})
        h.states.async_set(f"binary_sensor.test_wb_{side}_cable_connected", "off")
        h.states.async_set(f"sensor.test_wb_{side}_status", "idle")
    base = sem_multi_wallbox_config_entry
    left, right = base.data["ev_chargers"]
    entry = MockConfigEntry(
        domain=base.domain, version=base.version,
        minor_version=base.minor_version,
        data={**base.data, "ev_chargers": [left, {**right, "tariff_rate": OWN}]},
        options={})
    await _setup_sem(h, entry)

    coord = entry.runtime_data
    cheap = coord._ev_devices["ev_charger_1"]
    devices = list(coord._surplus_controller._devices.values())
    staged = coord._surplus_controller.device_tariffs.cycle(devices, {}, T_NOON)
    mine = [e for e in staged if e.device_id == cheap.device_id]
    assert len(mine) == 1
    assert mine[0].chargers == ((cheap.device_id, "ev_charger_1"),)
    assert mine[0].price == pytest.approx(OWN)
