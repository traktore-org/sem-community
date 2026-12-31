"""#1579 — a Huawei charge or sale stopped outside SEM still showed on.

SEM sent the grid charge (``forcible_charge_soc``) or the sale
(``forcible_discharge_soc``) once, and then took its own send as the proof
that it ran (#1509: four register writes per cycle are not taken). When the
battery stopped it outside SEM — the FusionSolar app, an inverter restart, a
charge limit of its own below SEM's target — SEM still showed "charging" or
"selling" until the plan block ended, and sent nothing (class 97: a
"don't send again" check keyed on what SEM sent, not on what the device
says).

``huawei_solar`` has the device's own answer: its "Forcible charge" sensor
on the battery device (unique id ``<serial>_forcible_charge_discharge_write``,
words ``Stopped`` / ``Charging at …W until …%`` / ``Discharging at …``),
read again after each of its services and every 15 min. SEM now reads that
sensor of THIS device. Its own send stands only while the sensor does not
say otherwise; a reading from before SEM's send says nothing.

Also (class 161): two packs on one battery device each sent the same charge,
two writes back to back, and each sent its own stop. They now share one
charge record per device.

Pinned:

* the app stop, the inverter restart: the charge and the sale go out again
  at the next cycle, and SEM does not show them meanwhile;
* the twins: a sensor that says the op runs, no sensor at all, a sensor not
  read since SEM's send, another inverter's sensor — no second send;
* a battery that ends the op at once (its own limit) is not sent it on every
  cycle: the second send waits 60 s, then twice as long each time;
* a stop starts the count again;
* two packs on one device: one charge, one re-send, one stop.
"""
from __future__ import annotations

from unittest.mock import MagicMock

import voluptuous as vol
from homeassistant.config_entries import ConfigEntryState
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from custom_components.solar_energy_management.tests.ha_plugin import MockConfigEntry

from custom_components.solar_energy_management.coordinator import reason_codes as RC
from custom_components.solar_energy_management.coordinator.actuate_battery import (
    actuate_battery,
)
from custom_components.solar_energy_management.coordinator.battery_adapters import (
    HuaweiBatteryAdapter,
    adapter_for,
)
from custom_components.solar_energy_management.coordinator.charger_types import (
    BatteryDecision,
    BatteryIntent,
)
from custom_components.solar_energy_management.coordinator.surplus_controller import (
    SurplusController,
)

#: what ``huawei_solar`` (2.0) registers its services with (``SOC_SCHEMA``)
_DEVICE_SCHEMA = vol.Schema({"device_id": vol.All(cv.string, str)})
_SOC_SCHEMA = _DEVICE_SCHEMA.extend({
    vol.Required("power"): cv.positive_int,
    vol.Required("target_soc"): vol.All(
        vol.Coerce(float), vol.Range(min=12, max=100)),
})

SERIAL = "HV1"
BATT = f"{SERIAL}/connected_energy_storage"
CHARGE, SELL, STOP = (
    "forcible_charge_soc", "forcible_discharge_soc", "stop_forcible_charge")


class Luna:
    """The LUNA2000 behind ``huawei_solar``, with its "Forcible charge"
    sensor. What the battery DOES is kept apart from what SEM was told, and
    the sensor shows it only when ``huawei_solar`` reads the device: after
    each of its services (``refresh``), or on its 15-min poll (``poll``).

    ``ends_at_once``: the battery ends each op as soon as it gets it (a
    charge limit of its own below SEM's target)."""

    def __init__(self, hass, battery_device: str, *, serial: str = SERIAL,
                 refresh: bool = True, ends_at_once: bool = False,
                 with_sensor: bool = True,
                 key: str = "forcible_charge_discharge_write") -> None:
        self.hass = hass
        self.battery_device = battery_device
        self.refresh = refresh
        self.ends_at_once = ends_at_once
        self.mode = "stopped"                  # "charge" / "discharge"
        self.target_soc: int | None = None
        self.power_w: int | None = None
        self.calls: list[tuple[str, dict]] = []
        self.sensor = ""
        if with_sensor:
            ent = er.async_get(hass).async_get_or_create(
                "sensor", "huawei_solar", f"{serial}_{key}",
                suggested_object_id="batteries_forcible_charge",
                device_id=battery_device)
            self.sensor = ent.entity_id
            self.poll()
        reg = hass.services.async_register
        reg("huawei_solar", CHARGE, self._charge, schema=_SOC_SCHEMA)
        reg("huawei_solar", SELL, self._discharge, schema=_SOC_SCHEMA)
        reg("huawei_solar", STOP, self._stop, schema=_DEVICE_SCHEMA)

    def poll(self) -> None:
        """``huawei_solar`` reads the device: the sensor shows what it does
        (its own words, sensor.py ``HuaweiSolarForcibleChargeEntity``)."""
        if not self.sensor:
            return
        if self.mode == "stopped":
            value = "Stopped"
        elif self.mode == "charge":
            value = f"Charging at {self.power_w}W until {self.target_soc}%"
        else:
            value = f"Discharging at {self.power_w}W until {self.target_soc}%"
        self.hass.states.async_set(self.sensor, value, {"mode": self.mode})

    def stop_outside(self) -> None:
        """The app's stop, an inverter restart: the device stops."""
        self.mode = "stopped"

    def _own(self, call) -> None:
        self.calls.append((call.service, dict(call.data)))
        if call.data.get("device_id") != self.battery_device:
            raise ServiceValidationError("not a Huawei battery device")

    def _done(self) -> None:
        if self.ends_at_once:
            self.mode = "stopped"
        if self.refresh:
            self.poll()

    async def _charge(self, call) -> None:
        self._own(call)
        self.mode = "charge"
        self.target_soc = int(call.data["target_soc"])
        self.power_w = int(call.data["power"])
        self._done()

    async def _discharge(self, call) -> None:
        self._own(call)
        self.mode = "discharge"
        self.target_soc = int(call.data["target_soc"])
        self.power_w = int(call.data["power"])
        self._done()

    async def _stop(self, call) -> None:
        self._own(call)
        self.mode = "stopped"
        self._done()

    def sent(self, service: str) -> list[dict]:
        return [d for c, d in self.calls if c == service]


def _route(hass, *lunas: Luna) -> None:
    """Several LUNAs behind one ``huawei_solar``: its services are
    registered once, and each call goes to the device it names."""
    def by_device(name: str):
        async def call(c):
            for lu in lunas:
                if c.data.get("device_id") == lu.battery_device:
                    return await getattr(lu, name)(c)
            return await getattr(lunas[0], name)(c)
        return call
    reg = hass.services.async_register
    reg("huawei_solar", CHARGE, by_device("_charge"), schema=_SOC_SCHEMA)
    reg("huawei_solar", SELL, by_device("_discharge"), schema=_SOC_SCHEMA)
    reg("huawei_solar", STOP, by_device("_stop"), schema=_DEVICE_SCHEMA)


def _huawei_home(hass, *identifiers: str) -> dict[str, str]:
    entry = MockConfigEntry(domain="huawei_solar", title="huawei_solar")
    entry.add_to_hass(hass)
    entry.mock_state(hass, ConfigEntryState.LOADED)
    reg = dr.async_get(hass)
    found = {}
    for ident in identifiers:
        dev = reg.async_get_or_create(
            config_entry_id=entry.entry_id,
            identifiers={("huawei_solar", ident)})
        found[ident] = dev.id
    return found


def _luna_home(hass, **luna):
    devs = _huawei_home(hass, SERIAL, BATT)
    lu = Luna(hass, devs[BATT], **luna)
    ad = adapter_for(hass, {})                 # zero settings, the live shape
    assert type(ad) is HuaweiBatteryAdapter
    ad._startup_orphan_checked = True
    return lu, ad


def _plan_charge(bid: str = "primary") -> BatteryDecision:
    return BatteryDecision(
        battery_id=bid, intent=BatteryIntent.FORCE_CHARGE, target_soc=100.0,
        charge_power_w=2250.0, duration_min=60,
        reason="scheduler SCHEDULED → plan block open — force charge",
        reason_code=RC.BATTERY_PLAN_CHARGE)


def _sc() -> SurplusController:
    sc = SurplusController(MagicMock())
    sc.hass.bus.async_fire = MagicMock()
    return sc


def _back_in_time(wait, secs: float) -> None:
    """The wait's clock, ``secs`` later."""
    assert wait.at is not None
    wait.at -= secs


# ─────────────────────────────────────────────────────────────────
# 1. The grid charge
# ─────────────────────────────────────────────────────────────────

class TestAChargeStoppedOutsideSEM:
    async def test_the_app_stop_is_sent_again(self, hass):
        """The charge runs; the app stops it; huawei_solar's poll shows it.
        The next cycle sends the charge again — before, nothing until the
        block ended, and SEM showed "charging"."""
        luna, ad = _luna_home(hass)
        for _ in range(3):
            await actuate_battery(_plan_charge(), ad, controller=_sc())
        assert len(luna.sent(CHARGE)) == 1 and luna.mode == "charge"

        luna.stop_outside()
        luna.poll()
        await actuate_battery(_plan_charge(), ad, controller=_sc())

        assert len(luna.sent(CHARGE)) == 2, "the stopped charge was never sent"
        assert luna.mode == "charge"
        assert ad.last_intent is BatteryIntent.FORCE_CHARGE
        assert ad.last_error is None

    async def test_twin_a_charge_that_runs_is_sent_once(self, hass):
        luna, ad = _luna_home(hass)
        for _ in range(6):
            await actuate_battery(_plan_charge(), ad, controller=_sc())
            luna.poll()
        assert len(luna.sent(CHARGE)) == 1

    async def test_twin_no_sensor_as_before(self, hass):
        """An install without the sensor: SEM's own send, as in #1509."""
        luna, ad = _luna_home(hass, with_sensor=False)
        for _ in range(4):
            await actuate_battery(_plan_charge(), ad, controller=_sc())
        luna.stop_outside()
        await actuate_battery(_plan_charge(), ad, controller=_sc())
        assert len(luna.sent(CHARGE)) == 1

    async def test_a_reading_from_before_the_send_says_nothing(self, hass):
        """huawei_solar did not read the device after SEM's send: the sensor
        still says "Stopped" from before. That is no news — no second send
        until a reading comes."""
        luna, ad = _luna_home(hass, refresh=False)
        assert hass.states.get(luna.sensor).state == "Stopped"
        for _ in range(4):
            await actuate_battery(_plan_charge(), ad, controller=_sc())
        assert len(luna.sent(CHARGE)) == 1
        assert ad.last_intent is BatteryIntent.FORCE_CHARGE

        luna.poll()                      # the 15-min poll: it charges
        await actuate_battery(_plan_charge(), ad, controller=_sc())
        assert len(luna.sent(CHARGE)) == 1

    async def test_the_inverter_restart(self, hass):
        """The sensor goes unavailable while the inverter restarts (no
        news), then reads "Stopped": the charge goes out again."""
        luna, ad = _luna_home(hass)
        await actuate_battery(_plan_charge(), ad, controller=_sc())
        luna.stop_outside()
        hass.states.async_set(luna.sensor, "unavailable")
        await actuate_battery(_plan_charge(), ad, controller=_sc())
        assert len(luna.sent(CHARGE)) == 1

        luna.poll()
        await actuate_battery(_plan_charge(), ad, controller=_sc())
        assert len(luna.sent(CHARGE)) == 2
        assert luna.mode == "charge"

    async def test_another_inverter_sensor_is_not_read(self, hass):
        """Two inverters: the other one's sensor says "Stopped"."""
        devs = _huawei_home(hass, SERIAL, BATT, "HV9", "HV9/connected_energy_storage")
        luna = Luna(hass, devs[BATT])
        ent = er.async_get(hass).async_get_or_create(
            "sensor", "huawei_solar", "HV9_forcible_charge_discharge_write",
            device_id=devs["HV9/connected_energy_storage"])
        ad = adapter_for(hass, {"inverter_device_id": devs[BATT]})
        ad._startup_orphan_checked = True
        for _ in range(3):
            await actuate_battery(_plan_charge(), ad, controller=_sc())
            hass.states.async_set(ent.entity_id, "Stopped")
        assert len(luna.sent(CHARGE)) == 1

    async def test_twin_another_inverter_charges_this_one_stopped(self, hass):
        """(review) The other inverter charges; THIS device stopped. A
        fleet-wide read would say "a charge runs" and send nothing."""
        devs = _huawei_home(hass, SERIAL, BATT, "HV9", "HV9/connected_energy_storage")
        luna = Luna(hass, devs[BATT])
        ent = er.async_get(hass).async_get_or_create(
            "sensor", "huawei_solar", "HV9_forcible_charge_discharge_write",
            device_id=devs["HV9/connected_energy_storage"])
        hass.states.async_set(ent.entity_id, "Charging at 3000W until 90%")
        ad = adapter_for(hass, {"inverter_device_id": devs[BATT]})
        ad._startup_orphan_checked = True
        await ad.command_force_charge(100.0, 2250.0, 60)
        luna.stop_outside()
        luna.poll()
        await ad.command_force_charge(100.0, 2250.0, 60)
        assert len(luna.sent(CHARGE)) == 2 and luna.mode == "charge"

    async def test_the_older_sensor_id(self, hass):
        """(review) The register's older name in the unique id."""
        luna, ad = _luna_home(hass, key="storage_forcible_charge_discharge_write")
        await ad.command_force_charge(100.0, 2250.0, 60)
        luna.stop_outside()
        luna.poll()
        await ad.command_force_charge(100.0, 2250.0, 60)
        assert len(luna.sent(CHARGE)) == 2

    async def test_a_battery_that_ends_it_at_once(self, hass):
        """The battery's own charge limit sits below SEM's target: it ends
        each charge as soon as it gets it. SEM sends it again once at once,
        then waits 60 s, then twice as long — never on every cycle."""
        luna, ad = _luna_home(hass, ends_at_once=True)
        for _ in range(10):
            await actuate_battery(_plan_charge(), ad, controller=_sc())
        assert len(luna.sent(CHARGE)) == 2
        assert ad.last_intent is not BatteryIntent.FORCE_CHARGE, (
            "SEM showed a charge the battery does not run")
        assert "ended SEM's charge" in (ad.last_error or "")

        wait = ad._charge_adapter._ends
        _back_in_time(wait, 61)
        for _ in range(5):
            await actuate_battery(_plan_charge(), ad, controller=_sc())
        assert len(luna.sent(CHARGE)) == 3
        assert wait.wait_s() == 120.0

        _back_in_time(wait, 61)              # not yet the 120 s
        await actuate_battery(_plan_charge(), ad, controller=_sc())
        assert len(luna.sent(CHARGE)) == 3

    async def test_a_stop_starts_the_count_again(self, hass):
        luna, ad = _luna_home(hass, ends_at_once=True)
        for _ in range(4):
            await ad.command_force_charge(100.0, 2250.0, 60)
        assert len(luna.sent(CHARGE)) == 2
        await ad.command_stop_force_charge()
        assert len(luna.sent(STOP)) == 1
        luna.ends_at_once = False
        await ad.command_force_charge(100.0, 2250.0, 60)
        assert len(luna.sent(CHARGE)) == 3 and luna.mode == "charge"
        assert ad.last_intent is BatteryIntent.FORCE_CHARGE

    async def test_ended_charge_then_the_block_ends(self, hass):
        """The block ends while SEM waits: one stop goes out (the device
        may run anything by now), and the plan's next block starts fresh."""
        luna, ad = _luna_home(hass, ends_at_once=True)
        for _ in range(3):
            await ad.command_force_charge(100.0, 2250.0, 60)
        await ad.command_stop_force_charge()
        await ad.command_stop_force_charge()
        assert len(luna.sent(STOP)) == 1
        assert ad.last_intent is BatteryIntent.STOP_FORCE_CHARGE


# ─────────────────────────────────────────────────────────────────
# 2. The sale
# ─────────────────────────────────────────────────────────────────

class TestASaleStoppedOutsideSEM:
    async def test_the_app_stop_is_sent_again(self, hass):
        luna, ad = _luna_home(hass)
        for _ in range(3):
            await ad.command_force_discharge(2000.0, 20.0)
        assert len(luna.sent(SELL)) == 1 and luna.mode == "discharge"

        luna.stop_outside()
        luna.poll()
        await ad.command_force_discharge(2000.0, 20.0)

        assert len(luna.sent(SELL)) == 2, "the stopped sale was never sent"
        assert luna.mode == "discharge"
        assert ad.last_intent is BatteryIntent.FORCE_DISCHARGE
        assert ad.last_error is None

    async def test_twin_a_sale_that_runs_is_sent_once(self, hass):
        luna, ad = _luna_home(hass)
        for _ in range(5):
            await ad.command_force_discharge(2000.0, 20.0)
            luna.poll()
        assert len(luna.sent(SELL)) == 1

    async def test_twin_no_sensor_as_before(self, hass):
        luna, ad = _luna_home(hass, with_sensor=False)
        await ad.command_force_discharge(2000.0, 20.0)
        luna.stop_outside()
        await ad.command_force_discharge(2000.0, 20.0)
        assert len(luna.sent(SELL)) == 1

    async def test_a_charge_on_the_device_ends_the_sale(self, hass):
        """The app started a charge: the device runs no sale of SEM's."""
        luna, ad = _luna_home(hass)
        await ad.command_force_discharge(2000.0, 20.0)
        luna.mode, luna.power_w, luna.target_soc = "charge", 1000, 90
        luna.poll()
        await ad.command_force_discharge(2000.0, 20.0)
        assert len(luna.sent(SELL)) == 2 and luna.mode == "discharge"

    async def test_a_battery_that_ends_it_at_once(self, hass):
        """At its own discharge limit the battery ends each sale at once:
        not a sale on every cycle, and not shown as selling."""
        luna, ad = _luna_home(hass, ends_at_once=True)
        for _ in range(10):
            ad._sale_sent = False            # as the pipeline, each cycle
            await ad.command_force_discharge(2000.0, 20.0)
        assert len(luna.sent(SELL)) == 2
        assert ad.last_intent is not BatteryIntent.FORCE_DISCHARGE
        assert "ended SEM's sale" in (ad.last_error or "")
        assert ad._sale_sent is False, "the shared limit must not wait for it"

        _back_in_time(ad._sale_ends, 61)
        await ad.command_force_discharge(2000.0, 20.0)
        assert len(luna.sent(SELL)) == 3

    async def test_the_sale_block_end_starts_the_count_again(self, hass):
        """(review) The battery ended the sale, so no stop goes out at the
        block's end; the next block's first end still goes out at once."""
        luna, ad = _luna_home(hass, ends_at_once=True)
        for _ in range(3):
            await ad.command_force_discharge(2000.0, 20.0)
        assert ad._sale_ends.ends == 2
        await ad.command_stop_force_discharge()
        assert luna.sent(STOP) == []
        assert ad._sale_ends.ends == 0
        luna.ends_at_once = False
        await ad.command_force_discharge(2000.0, 20.0)
        assert luna.mode == "discharge"

    async def test_a_stop_starts_the_count_again(self, hass):
        luna, ad = _luna_home(hass, ends_at_once=True)
        for _ in range(3):
            await ad.command_force_discharge(2000.0, 20.0)
        assert ad._sale_ends.ends == 2
        # a charge's stop to the device counts as a stop there
        await ad.command_stop_force_charge()
        assert len(luna.sent(STOP)) == 1
        assert ad._sale_ends.ends == 0


# ─────────────────────────────────────────────────────────────────
# 3. Two packs on one battery device: one charge record
# ─────────────────────────────────────────────────────────────────

def _two_packs(hass, **luna):
    devs = _huawei_home(hass, SERIAL, BATT)
    lu = Luna(hass, devs[BATT], **luna)
    shared: dict = {}
    a = HuaweiBatteryAdapter(hass, {"device_sales": shared})
    b = HuaweiBatteryAdapter(hass, {"device_sales": shared})
    a._startup_orphan_checked = b._startup_orphan_checked = True
    return lu, a, b


class TestTwoPacksOneDevice:
    async def test_one_charge_for_the_device(self, hass):
        luna, a, b = _two_packs(hass)
        for _ in range(3):
            await actuate_battery(_plan_charge("a"), a, controller=_sc())
            await actuate_battery(_plan_charge("b"), b, controller=_sc())
        assert len(luna.sent(CHARGE)) == 1, "each pack sent the same charge"
        assert a.last_intent is b.last_intent is BatteryIntent.FORCE_CHARGE

    async def test_twin_other_numbers_go_out(self, hass):
        luna, a, b = _two_packs(hass)
        await a.command_force_charge(100.0, 2250.0, 60)
        await b.command_force_charge(100.0, 1000.0, 60)
        assert [d["power"] for d in luna.sent(CHARGE)] == [2250, 1000]

    async def test_twin_no_sensor_each_pack_sends(self, hass):
        """No reading: the other pack's send is no proof for this one."""
        luna, a, b = _two_packs(hass, with_sensor=False)
        await a.command_force_charge(100.0, 2250.0, 60)
        await b.command_force_charge(100.0, 2250.0, 60)
        assert len(luna.sent(CHARGE)) == 2

    async def test_one_resend_after_the_app_stop(self, hass):
        luna, a, b = _two_packs(hass)
        await a.command_force_charge(100.0, 2250.0, 60)
        await b.command_force_charge(100.0, 2250.0, 60)
        luna.stop_outside()
        luna.poll()
        await a.command_force_charge(100.0, 2250.0, 60)
        await b.command_force_charge(100.0, 2250.0, 60)
        assert len(luna.sent(CHARGE)) == 2 and luna.mode == "charge"
        assert b.last_intent is BatteryIntent.FORCE_CHARGE

    async def test_one_stop_for_the_device(self, hass):
        luna, a, b = _two_packs(hass)
        await a.command_force_charge(100.0, 2250.0, 60)
        await b.command_force_charge(100.0, 2250.0, 60)
        await a.command_stop_force_charge()
        await b.command_stop_force_charge()
        assert len(luna.sent(STOP)) == 1, "a second stop right after the first"
        assert luna.mode == "stopped"
        assert b.last_intent is BatteryIntent.STOP_FORCE_CHARGE
        assert b._forcible_charging is False

    async def test_one_stop_on_normal_too(self, hass):
        luna, a, b = _two_packs(hass)
        await a.command_force_charge(100.0, 2250.0, 60)
        await b.command_force_charge(100.0, 2250.0, 60)
        await a.command_normal()
        await b.command_normal()
        assert len(luna.sent(STOP)) == 1
        assert b.last_intent is BatteryIntent.NORMAL

    async def test_twin_each_pack_on_its_own_device_stops(self, hass):
        devs = _huawei_home(hass, SERIAL, BATT, "HV2", "HV2/connected_energy_storage")
        one = Luna(hass, devs[BATT])
        two = Luna(hass, devs["HV2/connected_energy_storage"], serial="HV2")
        _route(hass, one, two)
        shared: dict = {}
        a = HuaweiBatteryAdapter(hass, {"device_sales": shared,
                                        "inverter_device_id": devs[BATT]})
        b = HuaweiBatteryAdapter(hass, {
            "device_sales": shared,
            "inverter_device_id": devs["HV2/connected_energy_storage"]})
        a._startup_orphan_checked = b._startup_orphan_checked = True
        await a.command_force_charge(100.0, 2250.0, 60)
        await b.command_force_charge(100.0, 2250.0, 60)
        assert len(one.sent(CHARGE)) == len(two.sent(CHARGE)) == 1
        await a.command_stop_force_charge()
        await b.command_stop_force_charge()
        assert len(one.sent(STOP)) == len(two.sent(STOP)) == 1

    async def test_a_new_power_one_send(self, hass):
        """(review) The plan's power moved: the first pack sends the new
        numbers, the other takes them."""
        luna, a, b = _two_packs(hass)
        await a.command_force_charge(100.0, 2250.0, 60)
        await b.command_force_charge(100.0, 2250.0, 60)
        await a.command_force_charge(100.0, 1500.0, 60)
        await b.command_force_charge(100.0, 1500.0, 60)
        assert [d["power"] for d in luna.sent(CHARGE)] == [2250, 1500]
        assert b.last_intent is BatteryIntent.FORCE_CHARGE

    async def test_a_charge_beside_a_sibling_sale_waits(self, hass):
        """(review, a sale wins) Pack b sells; pack a's plan says charge.
        Before the review, the two took turns on the device."""
        luna, a, b = _two_packs(hass)
        await b.command_force_discharge(2000.0, 20.0)
        for _ in range(4):
            await a.command_force_charge(100.0, 2250.0, 60)
            await b.command_force_discharge(2000.0, 20.0)
        assert luna.sent(CHARGE) == []
        assert len(luna.sent(SELL)) == 1 and luna.mode == "discharge"
        assert a.last_intent is not BatteryIntent.FORCE_CHARGE
        assert "sells now" in (a.last_error or "")

    async def test_twin_the_sale_over_the_charge_goes_out(self, hass):
        luna, a, b = _two_packs(hass)
        await b.command_force_discharge(2000.0, 20.0)
        await b.command_stop_force_discharge()
        await a.command_force_charge(100.0, 2250.0, 60)
        assert luna.mode == "charge"

    async def test_after_a_restart_no_pack_stops_the_other(self, hass):
        """(review) A fresh lifetime: pack b's first cycle checks the device
        for an op left over from before. Pack a's charge of this lifetime is
        SEM's, not left over."""
        luna, a, b = _two_packs(hass)
        a._startup_orphan_checked = b._startup_orphan_checked = False
        await a.command_force_charge(100.0, 2250.0, 60)
        await b.command_force_charge(100.0, 2250.0, 60)
        assert luna.sent(STOP) == [], "b stopped a's fresh charge"
        assert luna.mode == "charge"

    async def test_twin_after_a_restart_an_old_op_is_stopped(self, hass):
        luna, a, b = _two_packs(hass)
        a._startup_orphan_checked = b._startup_orphan_checked = False
        luna.mode, luna.power_w, luna.target_soc = "discharge", 3000, 20
        luna.poll()
        await a.command_normal()
        assert len(luna.sent(STOP)) == 1 and luna.mode == "stopped"

    async def test_both_ended_at_once_one_stop(self, hass):
        """(review) The device ends each charge at once: at the block's end
        one stop, not one per pack."""
        luna, a, b = _two_packs(hass, ends_at_once=True)
        for _ in range(3):
            await a.command_force_charge(100.0, 2250.0, 60)
            await b.command_force_charge(100.0, 2250.0, 60)
        await a.command_stop_force_charge()
        await b.command_stop_force_charge()
        assert len(luna.sent(STOP)) == 1
        assert b.last_intent is BatteryIntent.STOP_FORCE_CHARGE

    async def test_a_sale_ends_the_shared_charge(self, hass):
        """A sale went to the device: the shared charge is gone, so the
        next charge goes out and is not taken as standing."""
        luna, a, b = _two_packs(hass)
        await a.command_force_charge(100.0, 2250.0, 60)
        await b.command_force_discharge(2000.0, 20.0)
        assert luna.mode == "discharge"
        for _ in range(3):        # b's sale stop first, then the charge
            await b.command_force_charge(100.0, 2250.0, 60)
        assert luna.mode == "charge"


class TestTheWait:
    def test_the_steps(self):
        from custom_components.solar_energy_management.coordinator.battery_adapters.force_charge import (
            EndedWait,
        )
        w = EndedWait()
        steps = [w.ended(0.0) for _ in range(8)]
        assert steps == [0.0, 60.0, 120.0, 240.0, 480.0, 900.0, 900.0, 900.0]
        w.reset()
        assert (w.ends, w.left_s(0.0)) == (0, 0.0)


class TestTheDeviceIsAskedFirst:
    """AST pin: the "already sent" check of each Huawei op asks the
    device's own reading first, so a later edit cannot drop it."""

    @staticmethod
    def _calls_in_order(path: str, cls: str, fn: str) -> list[str]:
        import ast
        import pathlib
        root = pathlib.Path(__file__).resolve().parents[1]
        tree = ast.parse((root / path).read_text())
        for node in ast.walk(tree):
            if isinstance(node, ast.ClassDef) and node.name == cls:
                for item in node.body:
                    if isinstance(item, ast.AsyncFunctionDef) and item.name == fn:
                        calls = [n for n in ast.walk(item) if isinstance(n, ast.Call)
                                 and isinstance(n.func, ast.Attribute)]
                        calls.sort(key=lambda n: (n.lineno, n.col_offset))
                        return [n.func.attr for n in calls]
        raise AssertionError(f"{cls}.{fn} not found")

    def test_the_charge(self):
        names = self._calls_in_order(
            "coordinator/battery_adapters/force_charge.py",
            "HuaweiChargeAdapter", "start_forced_charge")
        assert "_ended_outside" in names and "_stands" in names
        assert names.index("_ended_outside") < names.index("_stands")

    def test_the_sale(self):
        names = self._calls_in_order(
            "coordinator/battery_adapters/huawei.py",
            "HuaweiBatteryAdapter", "command_force_discharge")
        assert "_sale_ended_outside" in names
        assert names.index("_sale_ended_outside") < names.index("async_call")
