"""#1417 round 2 — the car's cost used the house price, not the charger's own.

A charger may buy on its own tariff (#1417: a Messkonzept 12 cascade puts
the car and the heat pump on a cheaper second meter). Its cost sensor, its
plan and its cheap-hour gate read that price. The SESSION cost did not:
``_update_session_tracking`` priced every grid kWh at the house rate. The
session cost feeds the lifetime EV cost, and the Money tab's car row is
that cost ÷ the kWh — so the reporter's car read 0.33 (the house's 0.339 at
97 % grid) while the car paid 0.20.

The fix: one reader, ``DeviceTariffs.booked_price`` — the price the import
booking gives the device's kWh (its own, or a shared meter's one price) —
read by the booking, the device cost sensor and the session alike.
"""
from __future__ import annotations

import ast
import time
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from custom_components.solar_energy_management.coordinator.device_tariff import (
    DeviceTariffs, apply_tariff,
)
from custom_components.solar_energy_management.coordinator.ev_control import (
    EVControlMixin,
)
from custom_components.solar_energy_management.coordinator.types import (
    PowerFlows, SessionData,
)

from .test_812_device_tariff import T_NOON

HOUSE = 0.339
OWN = 0.20
METER = "sensor.cascade_meter"
PRICE = "sensor.car_price"


def _device(did, *, rate=0.0, entity="", meter=""):
    d = SimpleNamespace(device_id=did, name=did, rated_power=11000.0,
                        tariff_rate=0.0, tariff_entity="", tariff_meter="",
                        _tariff_level=None, tariff_inputs=None)
    d.get_current_consumption = lambda: 0.0
    apply_tariff(d, {"tariff_rate": rate, "tariff_entity": entity,
                     "tariff_meter": meter})
    return d


def _hass(states=None):
    states = {k: SimpleNamespace(state=str(v), attributes={})
              for k, v in (states or {METER: 100.0}).items()}
    hass = MagicMock()
    hass.states.get = lambda eid: states.get(eid)
    return hass


def _host(car, *, others=(), hass=None, battery_cost_rate=0.0):
    """The #753/#793 session harness, with a surplus controller that knows
    the devices (as the coordinator's does: chargers are registered)."""
    h = SimpleNamespace()
    h.config = {"update_interval": 3600}          # 1 h cycles: W == kWh×1000
    h._boot_monotonic = time.monotonic() - 9999.0
    h._last_ev_connected = True
    h._ev_conn_confirmed = {"": True}
    h._ev_conn_streak = {}
    h._session_data = SessionData(
        active=True, start_time="2026-11-28T08:00:00+01:00")
    h._storage = MagicMock()
    h._ev_device = car
    h._this_charger_power = lambda ev, p: float(getattr(p, "ev_power", 0.0))
    h._energy_calculator = SimpleNamespace(
        _import_rate=HOUSE, ev_battery_cost_rate=lambda: battery_cost_rate)
    devices = {d.device_id: d for d in (*others, car) if d is not None}
    h._surplus_controller = SimpleNamespace(
        device_tariffs=DeviceTariffs(hass or _hass()), _devices=devices)
    return h


def _tick(h, flows, draw=None):
    if draw is None:
        draw = flows.solar_to_ev + flows.grid_to_ev + flows.battery_to_ev
    p = SimpleNamespace(ev_connected=True, ev_power=draw,
                        ev_connected_per_charger=None)
    EVControlMixin._confirm_ev_connection(h, p)
    EVControlMixin._update_session_tracking(h, p, flows)


@pytest.mark.unit
class TestTheCarPaysItsOwnPrice:
    def test_grid_kwh_on_an_own_rate_cost_the_own_rate(self):
        # THE regression: 2 kWh from the grid on a 0.20 charger cost 0.40,
        # not the house's 0.678.
        h = _host(_device("car", rate=OWN))
        _tick(h, PowerFlows(grid_to_ev=2000.0))
        assert h._session_data.cost_chf == pytest.approx(2.0 * OWN)

    def test_the_issue_shape_97_percent_grid_reads_the_own_price(self):
        h = _host(_device("car", rate=OWN))
        _tick(h, PowerFlows(solar_to_ev=200.0, battery_to_ev=100.0,
                            grid_to_ev=9700.0))
        sd = h._session_data
        assert sd.cost_chf / sd.energy_kwh == pytest.approx(0.97 * OWN)

    def test_a_charger_without_its_own_tariff_keeps_the_house_rate(self):
        h = _host(_device("car"))
        _tick(h, PowerFlows(grid_to_ev=2000.0))
        assert h._session_data.cost_chf == pytest.approx(2.0 * HOUSE)

    def test_an_own_price_entity_is_read(self):
        h = _host(_device("car", entity=PRICE), hass=_hass({PRICE: 0.12}))
        _tick(h, PowerFlows(grid_to_ev=2000.0))
        assert h._session_data.cost_chf == pytest.approx(2.0 * 0.12)

    def test_an_unreadable_own_price_falls_back_as_the_booking_does(self):
        # no number and no fixed rate: the booking prices at the house
        # rate (#812), so does the session
        h = _host(_device("car", entity=PRICE),
                  hass=_hass({PRICE: "unavailable"}))
        _tick(h, PowerFlows(grid_to_ev=2000.0))
        assert h._session_data.cost_chf == pytest.approx(2.0 * HOUSE)
        # …with a fixed rate behind it, that rate
        h = _host(_device("car", rate=OWN, entity=PRICE),
                  hass=_hass({PRICE: "unavailable"}))
        _tick(h, PowerFlows(grid_to_ev=2000.0))
        assert h._session_data.cost_chf == pytest.approx(2.0 * OWN)

    def test_a_negative_own_spot_price_is_a_price(self):
        # the car's own price, not the house's: the rate passes through…
        from custom_components.solar_energy_management.coordinator.ev_control import (
            _charger_grid_rate,
        )
        h = _host(_device("car", entity=PRICE), hass=_hass({PRICE: -0.05}))
        assert _charger_grid_rate(h) == pytest.approx(-0.05)
        # …and a session cycle never books below 0 (session_energy.step),
        # as on a negative house price
        _tick(h, PowerFlows(grid_to_ev=2000.0))
        assert h._session_data.cost_chf == 0.0

    def test_battery_kwh_keep_what_the_pack_cost_to_fill(self):
        # the pack sits behind the house meter: its kWh cost what filling
        # it cost (#793), not the car's own grid price
        h = _host(_device("car", rate=OWN), battery_cost_rate=0.30)
        _tick(h, PowerFlows(battery_to_ev=1000.0, grid_to_ev=1000.0))
        assert h._session_data.cost_chf == pytest.approx(0.30 + OWN)

    def test_kwh_no_flow_placed_are_grid_at_the_own_rate(self):
        # no flow said where the draw came from: booked as grid
        # (session_energy.step), priced as the car's grid
        h = _host(_device("car", rate=OWN))
        _tick(h, PowerFlows(), draw=3000.0)
        sd = h._session_data
        assert sd.grid_energy_kwh == pytest.approx(3.0)
        assert sd.cost_chf == pytest.approx(3.0 * OWN)


@pytest.mark.unit
class TestASharedMeterHasOnePrice:
    def test_the_car_pays_the_meters_price(self):
        # heat pump first at 0.18, car at 0.25 on the same meter: the
        # booking uses the meter's one price (the first device's) and a
        # Repair names them; the session follows the booking
        pump = _device("heat_pump", rate=0.18, meter=METER)
        car = _device("car", rate=0.25, meter=METER)
        h = _host(car, others=(pump,))
        _tick(h, PowerFlows(grid_to_ev=2000.0))
        assert h._session_data.cost_chf == pytest.approx(2.0 * 0.18)

    def test_booked_price_is_the_price_the_booking_uses(self):
        # the oracle: for every device, the price a cost reader reads ==
        # the price of the cycle entry that books its kWh
        pump = _device("heat_pump", rate=0.18, meter=METER)
        car = _device("car", rate=0.25, meter=METER)
        solo = _device("solo", rate=0.22)
        house = _device("house_load")
        devices = [pump, car, solo, house]
        t = DeviceTariffs(_hass())
        by_id = {e.device_id: e.price for e in t.cycle(devices, {}, T_NOON)}
        assert t.booked_price(pump, devices) == by_id[f"meter:{METER}"]
        assert t.booked_price(car, devices) == by_id[f"meter:{METER}"]
        assert t.booked_price(solo, devices) == by_id["solo"]
        assert t.booked_price(house, devices) is None
        assert "house_load" not in by_id


@pytest.mark.unit
class TestEachChargerReadsItsOwn:
    def test_two_chargers_two_prices(self):
        cheap = _device("car_a", rate=OWN)
        plain = _device("car_b")
        h = _host(cheap, others=(plain,))
        _tick(h, PowerFlows(grid_to_ev=1000.0))
        assert h._session_data.cost_chf == pytest.approx(OWN)
        h2 = _host(plain, others=(cheap,))
        _tick(h2, PowerFlows(grid_to_ev=1000.0))
        assert h2._session_data.cost_chf == pytest.approx(HOUSE)

    def test_a_controller_with_no_tariffs_keeps_the_house_rate(self):
        h = _host(_device("car", rate=OWN))
        h._surplus_controller = MagicMock()   # booked_price → a mock
        _tick(h, PowerFlows(grid_to_ev=1000.0))
        assert h._session_data.cost_chf == pytest.approx(HOUSE)
        h._surplus_controller = None
        h._session_data = SessionData(active=True, start_time="2026-11-28T08:00:00+01:00")
        _tick(h, PowerFlows(grid_to_ev=1000.0))
        assert h._session_data.cost_chf == pytest.approx(HOUSE)


@pytest.mark.unit
class TestTheMoneyTabRow:
    def test_the_lifetime_cost_gets_the_own_price(self):
        # the Money tab's car row = lifetime_ev_cost ÷ lifetime_ev_energy;
        # the session end hands storage the session's cost
        h = _host(_device("car", rate=OWN))
        _tick(h, PowerFlows(grid_to_ev=4000.0))
        p = SimpleNamespace(ev_connected=False, ev_power=0.0,
                            ev_connected_per_charger=None)
        EVControlMixin._update_session_tracking(h, p, PowerFlows())
        kwargs = h._storage.update_lifetime_ev_stats.call_args.kwargs
        assert kwargs["cost"] / kwargs["session_energy"] == pytest.approx(OWN)
        record = h._storage.add_session_to_history.call_args.args[0]
        assert record["cost"] == pytest.approx(4.0 * OWN)


@pytest.mark.unit
class TestTheCostSensorShowsTheBookedPrice:
    def test_a_shared_meter_shows_its_one_price(self):
        from custom_components.solar_energy_management.coordinator.coordinator import (
            SEMCoordinator,
        )
        pump = _device("heat_pump", rate=0.18, meter=METER)
        car = _device("car", rate=0.25, meter=METER)
        calc = SimpleNamespace(
            booking_day=date(2026, 11, 28), _import_rate=HOUSE,
            get_device_tariff=lambda did, day: {"daily_cost": 0.0,
                                                "daily_grid_kwh": 0.0})
        host = SimpleNamespace(
            _energy_calculator=calc,
            _surplus_controller=SimpleNamespace(
                device_tariffs=DeviceTariffs(_hass()),
                _devices={"heat_pump": pump, "car": car}))
        out = SEMCoordinator._device_tariff_books(host)
        assert out["tariff_price_car"] == pytest.approx(0.18)
        assert out["tariff_price_heat_pump"] == pytest.approx(0.18)
        assert out["tariff_price_source_car"] == "own"


# ── guard: the session never prices from the house rate on its own ────────

EV_CONTROL = (Path(__file__).resolve().parent.parent
              / "coordinator" / "ev_control.py")
#: every way to read the house's import price now
HOUSE_PRICE_NAMES = {"_import_rate", "get_current_import_rate",
                     "tariff_current_import_rate", "current_import_rate"}


@pytest.mark.unit
def test_ev_control_reads_the_house_rate_in_one_place():
    """(#1417) Class 207: every price of the car's kWh goes through
    ``_charger_grid_rate`` (the booked price). A new read of the house
    rate in this file would price a charger on its own tariff at the
    house's again."""
    tree = ast.parse(EV_CONTROL.read_text())
    readers = []
    for fn in ast.walk(tree):
        if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for node in ast.walk(fn):
            name = (node.attr if isinstance(node, ast.Attribute)
                    else node.value if isinstance(node, ast.Constant) else None)
            if name in HOUSE_PRICE_NAMES:
                readers.append(fn.name)
    assert readers, "the guard must find the one reader"
    assert set(readers) == {"_charger_grid_rate"}, readers


# ── the real setup: the charger's own row reaches the session ────────────

@pytest.mark.asyncio
async def test_a_real_setup_prices_each_charger_by_its_own_row(
    sem_real_hass, sem_multi_wallbox_config_entry,
):
    """The fields are saved on the charger's row; setup puts them on the
    registered device; the session reads that device. One charger on 0.20,
    its sibling on the house rate."""
    from pytest_homeassistant_custom_component.common import MockConfigEntry

    from custom_components.solar_energy_management.coordinator.ev_control import (
        _charger_grid_rate,
    )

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
    plain = coord._ev_devices["ev_charger"]
    assert cheap in coord._surplus_controller._devices.values()
    house = coord._energy_calculator._import_rate
    assert house != pytest.approx(OWN)
    saved = coord._ev_device
    try:
        coord._ev_device = cheap
        assert _charger_grid_rate(coord) == pytest.approx(OWN)
        coord._ev_device = plain
        assert _charger_grid_rate(coord) == house
    finally:
        coord._ev_device = saved
