"""#1509 round 4 (@bekovan, also #1578) — a Huawei grid charge never ran.

The night plan charged the LUNA from 21:00. At 21:04 the decision log said
``start_forced_charge failed: No inverter_device_id configured`` and the
battery stayed at about 20 W, night after night.

``HuaweiBatteryAdapter`` finds the battery device by itself in the device
registry: nothing in setup ever writes ``inverter_device_id``. Its grid
charge part (``HuaweiChargeAdapter``) was built from the raw settings and
read the device id there only, so on every install the charge had no device
(class 26: a key every test hands in and no install has). The sale through
the same device worked, because it reads the owner's own id.

The stand-in below is the LUNA itself: what it does (charging, at what
target and power) is kept apart from what SEM was told. ``huawei_solar``
refuses a device that is not its battery, as the real integration does.

Pinned:

* zero settings, the combined battery device: the plan's charge reaches the
  LUNA, and the stop after it reaches the same device;
* the combined device is the one taken beside ``Battery 1``;
* a set device id still wins;
* the LUNA says no: FAILED names the device's answer;
* no Huawei battery device at all: SEM says it has no charge control (the
  plan and the actuator ask the same answer) and sends nothing;
* the same honest answer for GoodWe without its work mode select;
* the grid charge stays opt-in: with no settings the scheduler plans none,
  not even at a negative price — so this fix starts no charge nobody asked.
"""
from __future__ import annotations

from unittest.mock import MagicMock

import pytest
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
    GoodWeBatteryAdapter,
    HuaweiBatteryAdapter,
    adapter_for,
)
from custom_components.solar_energy_management.coordinator.battery_adapters.force_charge import (
    ChargeCommand,
    ChargeCommandStatus,
    HuaweiChargeAdapter,
)
from custom_components.solar_energy_management.coordinator.battery_charge_scheduler import (
    BatteryChargeScheduler,
    SchedulerConfig,
    SchedulerState,
)
from custom_components.solar_energy_management.coordinator.charger_types import (
    BatteryDecision,
    BatteryIntent,
)
from custom_components.solar_energy_management.coordinator.decision_log import (
    NO_CHARGE_VERB,
)
from custom_components.solar_energy_management.coordinator.surplus_controller import (
    SurplusController,
)


#: what ``huawei_solar`` (2.0.0b2, wlcrs) registers its SOC services with:
#: these fields only, a target of 12-100 % (services.py ``SOC_SCHEMA``)
_DEVICE_SCHEMA = vol.Schema({"device_id": vol.All(cv.string, str)})
_SOC_SCHEMA = _DEVICE_SCHEMA.extend({
    vol.Required("power"): cv.positive_int,
    vol.Required("target_soc"): vol.All(
        vol.Coerce(float), vol.Range(min=12, max=100)),
})


class Luna:
    """The LUNA2000 behind ``huawei_solar``: what the battery DOES, kept
    apart from what SEM was told. Its services refuse what the real ones
    refuse: another device, a field they do not list, a power above the
    battery's own maximum."""

    def __init__(self, hass, battery_device: str, refuse: str = "",
                 max_charge_w: int = 5000, max_discharge_w: int = 5000) -> None:
        self.battery_device = battery_device
        self.refuse = refuse
        self.max_charge_w = max_charge_w
        self.max_discharge_w = max_discharge_w
        self.mode = "stopped"                  # "charge" / "discharge"
        self.target_soc: int | None = None
        self.power_w: int | None = None
        self.calls: list[tuple[str, dict]] = []
        reg = hass.services.async_register
        reg("huawei_solar", "forcible_charge_soc", self._charge,
            schema=_SOC_SCHEMA)
        reg("huawei_solar", "forcible_discharge_soc", self._discharge,
            schema=_SOC_SCHEMA)
        reg("huawei_solar", "stop_forcible_charge", self._stop,
            schema=_DEVICE_SCHEMA)

    @property
    def charging(self) -> bool:
        return self.mode == "charge"

    def _own(self, call, top: int | None = None) -> None:
        self.calls.append((call.service, dict(call.data)))
        if call.data.get("device_id") != self.battery_device:
            # what huawei_solar says for a device that is not its battery
            raise ServiceValidationError("not a Huawei battery device")
        if top is not None and call.data["power"] > top:
            raise ValueError(f"Power cannot be more than {top}W")
        if self.refuse:
            raise ServiceValidationError(self.refuse)

    async def _charge(self, call) -> None:
        self._own(call, self.max_charge_w)
        self.mode = "charge"
        self.target_soc = int(call.data["target_soc"])
        self.power_w = int(call.data["power"])

    async def _discharge(self, call) -> None:
        self._own(call, self.max_discharge_w)
        self.mode = "discharge"
        self.target_soc = int(call.data["target_soc"])
        self.power_w = int(call.data["power"])

    async def _stop(self, call) -> None:
        self._own(call)
        self.mode = "stopped"

    def sent(self, service: str) -> list[dict]:
        return [d for c, d in self.calls if c == service]


def _max_number(hass, serial: str, key: str, top: float) -> str:
    """``huawei_solar``'s number for the battery's maximum power, whose range
    is the battery's own limit (``static_maximum_key``)."""
    ent = er.async_get(hass).async_get_or_create(
        "number", "huawei_solar", f"{serial}_{key}",
        suggested_object_id=f"batteries_{key}")
    hass.states.async_set(ent.entity_id, "2000", {"min": 0, "max": top})
    return ent.entity_id


def _huawei_home(hass, *identifiers: str) -> dict[str, str]:
    """``huawei_solar`` loaded, with its devices as the registry has them."""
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


def _plan_charge(bid: str = "primary") -> BatteryDecision:
    """What the night plan hands the battery in an open block."""
    return BatteryDecision(
        battery_id=bid, intent=BatteryIntent.FORCE_CHARGE, target_soc=100.0,
        charge_power_w=2250.0, duration_min=60,
        reason="scheduler SCHEDULED → plan block open — force charge",
        reason_code=RC.BATTERY_PLAN_CHARGE)


def _plan_stop(bid: str = "primary") -> BatteryDecision:
    return BatteryDecision(
        battery_id=bid, intent=BatteryIntent.STOP_FORCE_CHARGE,
        reason="scheduler: target reached", reason_code=RC.BATTERY_PLAN_CHARGE)


def _sc() -> SurplusController:
    sc = SurplusController(MagicMock())
    sc.hass.bus.async_fire = MagicMock()
    return sc


# ─────────────────────────────────────────────────────────────────
# 1. The reporter's night: zero settings, the device found by SEM
# ─────────────────────────────────────────────────────────────────

class TestThePlanChargeReachesTheLuna:
    async def test_the_combined_battery_device(self, hass):
        """@bekovan's home: the plan's block is open, the LUNA charges."""
        devs = _huawei_home(hass, "HV1", "HV1/connected_energy_storage")
        luna = Luna(hass, devs["HV1/connected_energy_storage"])
        ad = adapter_for(hass, {})                 # what setup hands it
        assert type(ad) is HuaweiBatteryAdapter
        assert "inverter_device_id" not in ad._config, "the live shape"

        await actuate_battery(_plan_charge(), ad, controller=_sc())

        assert luna.charging, f"the LUNA never charged: {ad.last_error}"
        assert (luna.target_soc, luna.power_w) == (100, 2250)
        assert ad.last_error is None
        assert ad.last_intent is BatteryIntent.FORCE_CHARGE

    async def test_the_stop_reaches_the_same_device(self, hass):
        devs = _huawei_home(hass, "HV1", "HV1/connected_energy_storage")
        luna = Luna(hass, devs["HV1/connected_energy_storage"])
        ad = adapter_for(hass, {})
        await actuate_battery(_plan_charge(), ad, controller=_sc())
        assert luna.charging

        await actuate_battery(_plan_stop(), ad, controller=_sc())

        assert not luna.charging, "SEM's own charge ran on after its stop"
        assert ad.last_intent is BatteryIntent.STOP_FORCE_CHARGE
        assert [c for c, _ in luna.calls] == [
            "forcible_charge_soc", "stop_forcible_charge"]

    async def test_the_combined_device_beside_a_battery_device(self, hass):
        """PROD's registry: ``Battery 1`` and the combined device both
        exist. huawei_solar 2.0 takes only the combined one."""
        devs = _huawei_home(hass, "HV1", "HV1/battery_1", BATT)
        luna = Luna(hass, devs[BATT])
        ad = adapter_for(hass, {})

        await actuate_battery(_plan_charge(), ad, controller=_sc())

        assert luna.charging, ad.last_error

    async def test_a_set_device_id_still_wins(self, hass):
        devs = _huawei_home(hass, "HV1", "HV1/connected_energy_storage",
                            "HV2/battery_1")
        luna = Luna(hass, devs["HV2/battery_1"])
        ad = adapter_for(hass, {"inverter_device_id": devs["HV2/battery_1"]})

        await actuate_battery(_plan_charge(), ad, controller=_sc())

        assert luna.charging, ad.last_error

    async def test_the_charge_part_follows_its_owner(self, hass):
        """One reader of the device: the part asks the battery adapter, so a
        device the owner finds later is the one the charge takes."""
        devs = _huawei_home(hass, "HV1", "HV1/connected_energy_storage")
        luna = Luna(hass, devs["HV1/connected_energy_storage"])
        ad = HuaweiBatteryAdapter(hass, {})
        ad._inverter_device_id = ""
        assert ad.supports_forced_charge is False
        ad._inverter_device_id = devs["HV1/connected_energy_storage"]
        assert ad.supports_forced_charge is True

        await ad.command_force_charge(100.0, 2250.0, 60)

        assert luna.charging, ad.last_error

    async def test_the_luna_says_no(self, hass):
        """A refusal by the device is FAILED with the device's own words —
        never the old "no device" that hid the cause."""
        devs = _huawei_home(hass, "HV1", "HV1/connected_energy_storage")
        luna = Luna(hass, devs["HV1/connected_energy_storage"],
                    refuse="battery busy")
        ad = adapter_for(hass, {})

        await ad.command_force_charge(100.0, 2250.0, 60)

        assert not luna.charging
        assert "battery busy" in (ad.last_error or "")
        assert "inverter_device_id" not in (ad.last_error or "")
        assert ad.last_intent is not BatteryIntent.FORCE_CHARGE

    async def test_a_lone_charge_part_reads_its_settings(self, hass):
        """The twin: built alone (as the older tests do), the settings."""
        devs = _huawei_home(hass, "HV1", "HV1/connected_energy_storage")
        luna = Luna(hass, devs["HV1/connected_energy_storage"])
        part = HuaweiChargeAdapter(
            hass, {"inverter_device_id": devs["HV1/connected_energy_storage"]})

        status = await part.start_forced_charge(ChargeCommand(
            target_soc=90.0, max_power_w=2000.0, duration_minutes=60))

        assert status.status is ChargeCommandStatus.CHARGING
        assert (luna.charging, luna.target_soc) == (True, 90)


# ─────────────────────────────────────────────────────────────────
# 1b. The call as huawei_solar takes it
# ─────────────────────────────────────────────────────────────────

BATT = "HV1/connected_energy_storage"


def _luna_home(hass, **luna):
    devs = _huawei_home(hass, "HV1", BATT)
    return Luna(hass, devs[BATT], **luna), adapter_for(hass, {})


class TestTheCallTheServiceTakes:
    async def test_only_the_fields_the_service_lists(self, hass):
        """The old call also sent ``duration`` (a field of the other
        service, ``forcible_charge``): refused on every try."""
        luna, ad = _luna_home(hass)
        await ad.command_force_charge(100.0, 2250.0, 60)
        assert luna.sent("forcible_charge_soc") == [
            {"device_id": luna.battery_device, "target_soc": 100,
             "power": 2250}]

    async def test_a_target_below_the_service_range(self, hass):
        luna, ad = _luna_home(hass)
        await ad.command_force_charge(8.0, 2250.0, 60)
        assert luna.charging, ad.last_error
        assert luna.target_soc == 12

    async def test_a_standing_charge_is_not_sent_again(self, hass):
        """Each cycle hands the same block: one send, as for the sale."""
        luna, ad = _luna_home(hass)
        for _ in range(5):
            await actuate_battery(_plan_charge(), ad, controller=_sc())
        assert len(luna.sent("forcible_charge_soc")) == 1
        assert ad.last_intent is BatteryIntent.FORCE_CHARGE
        assert ad.last_error is None

    async def test_a_new_power_is_sent(self, hass):
        luna, ad = _luna_home(hass)
        await ad.command_force_charge(100.0, 2250.0, 60)
        await ad.command_force_charge(100.0, 2300.0, 60)   # under 100 W
        await ad.command_force_charge(100.0, 1500.0, 60)
        assert [d["power"] for d in luna.sent("forcible_charge_soc")] == [
            2250, 1500]
        assert luna.power_w == 1500

    async def test_after_a_stop_the_next_block_is_sent(self, hass):
        luna, ad = _luna_home(hass)
        await actuate_battery(_plan_charge(), ad, controller=_sc())
        await actuate_battery(_plan_stop(), ad, controller=_sc())
        await actuate_battery(_plan_charge(), ad, controller=_sc())
        assert luna.charging
        assert len(luna.sent("forcible_charge_soc")) == 2

    async def test_charge_sale_charge(self, hass):
        """(review) A sale replaces SEM's charge on the device. The next
        charge with the same numbers must go out, not read as standing."""
        luna, ad = _luna_home(hass)
        await ad.command_force_charge(100.0, 2250.0, 60)
        await ad.command_force_discharge(2000.0, 20.0)
        assert luna.mode == "discharge"
        for _ in range(3):                 # the sale's stop, then the charge
            await ad.command_force_charge(100.0, 2250.0, 60)
        assert luna.mode == "charge", "SEM said charging, the LUNA was idle"
        assert ad.last_intent is BatteryIntent.FORCE_CHARGE

    async def test_a_stop_by_the_other_pack_ends_the_charge(self, hass):
        """(review) Two packs on one device: a stop sent by the other pack
        ends this pack's charge too, so it goes out again."""
        devs = _huawei_home(hass, "HV1", BATT)
        luna = Luna(hass, devs[BATT])
        shared: dict = {}
        a = HuaweiBatteryAdapter(hass, {"device_sales": shared})
        b = HuaweiBatteryAdapter(hass, {"device_sales": shared})
        a._startup_orphan_checked = b._startup_orphan_checked = True
        await a.command_force_charge(100.0, 2250.0, 60)
        await b.command_force_discharge(2000.0, 20.0)
        await b.command_stop_force_discharge()
        assert luna.mode == "stopped"
        await a.command_force_charge(100.0, 2250.0, 60)
        assert luna.mode == "charge"

    async def test_a_refused_start_is_sent_again_later(self, hass, monkeypatch):
        luna, ad = _luna_home(hass, refuse="battery busy")
        await ad.command_force_charge(100.0, 2250.0, 60)
        assert not luna.charging
        luna.refuse = ""
        part = ad._charge_adapter
        monkeypatch.setattr(part, "_start_failed_at",
                            part._start_failed_at - 3600)
        await ad.command_force_charge(100.0, 2250.0, 60)
        assert luna.charging, ad.last_error


class TestTheBatteryOwnMaximum:
    """The setting said 5000 W; a LUNA2000-5 takes 2500 W. The service
    refuses more than the battery's own maximum."""

    async def test_the_charge_takes_the_battery_maximum(self, hass):
        luna, ad = _luna_home(hass, max_charge_w=2500)
        _max_number(hass, "HV1", "storage_maximum_charging_power", 2500)
        await ad.command_force_charge(100.0, 5000.0, 60)
        assert luna.charging, ad.last_error
        assert luna.power_w == 2500

    async def test_no_number_the_device_answers(self, hass):
        """Not found: sent as asked, and the device's words are the error."""
        luna, ad = _luna_home(hass, max_charge_w=2500)
        await ad.command_force_charge(100.0, 5000.0, 60)
        assert not luna.charging
        assert "Power cannot be more than 2500W" in (ad.last_error or "")

    async def test_a_number_with_no_range_is_not_read(self, hass):
        luna, ad = _luna_home(hass)
        ent = _max_number(hass, "HV1", "storage_maximum_charging_power", 0)
        hass.states.async_set(ent, "unavailable", {})
        await ad.command_force_charge(100.0, 3000.0, 60)
        assert luna.power_w == 3000

    async def test_another_inverter_number_is_not_read(self, hass):
        luna, ad = _luna_home(hass)
        _max_number(hass, "HV9", "storage_maximum_charging_power", 1000)
        await ad.command_force_charge(100.0, 3000.0, 60)
        assert luna.power_w == 3000

    async def test_the_sale_takes_the_battery_maximum(self, hass):
        luna, ad = _luna_home(hass, max_discharge_w=2500)
        ad._max_discharge_w = 5000.0
        _max_number(hass, "HV1", "storage_maximum_discharging_power", 2500)
        await ad.command_force_discharge(5000.0, 20.0)
        assert luna.mode == "discharge", ad.last_error
        assert luna.power_w == 2500

    async def test_a_sale_reserve_below_the_service_range(self, hass):
        """A reserve of 5 %: the service takes 12-100 %, so the sale stops
        at 12 % — before, every sale was refused."""
        luna, ad = _luna_home(hass)
        await ad.command_force_discharge(2000.0, 5.0)
        assert luna.mode == "discharge", ad.last_error
        assert luna.target_soc == 12


class TestTwoPacksOneDevice:
    async def test_a_stop_for_nothing_keeps_the_sibling_sale(self, hass):
        """(#1275) Two packs on one battery device: one sells, the other's
        plan says stop its charge. That pack runs none, and the device's
        one stop would end the sale."""
        devs = _huawei_home(hass, "HV1", BATT)
        luna = Luna(hass, devs[BATT])
        shared: dict = {}
        seller = HuaweiBatteryAdapter(hass, {"device_sales": shared})
        other = HuaweiBatteryAdapter(hass, {"device_sales": shared})
        seller._startup_orphan_checked = other._startup_orphan_checked = True
        await seller.command_force_discharge(2000.0, 20.0)
        assert luna.mode == "discharge"

        await other.command_stop_force_charge()

        assert luna.mode == "discharge", "the stop ended the other pack's sale"
        assert luna.sent("stop_forcible_charge") == []
        assert other.last_intent is BatteryIntent.STOP_FORCE_CHARGE

    async def test_twin_its_own_charge_is_stopped(self, hass):
        luna, ad = _luna_home(hass)
        await ad.command_force_charge(100.0, 2250.0, 60)
        await ad.command_stop_force_charge()
        assert luna.mode == "stopped"


# ─────────────────────────────────────────────────────────────────
# 2. No battery device: SEM says it has no charge control
# ─────────────────────────────────────────────────────────────────

class TestNoDeviceNoChargeControl:
    async def test_a_huawei_with_no_battery_device(self, hass):
        """A solar-only Huawei (an inverter, no LUNA): the plan is told
        there is no charge control, and the actuator sends nothing."""
        _huawei_home(hass, "HV1")
        calls: list = []
        hass.services.async_register(
            "huawei_solar", "forcible_charge_soc",
            lambda call: calls.append(call))
        ad = adapter_for(hass, {})
        assert type(ad) is HuaweiBatteryAdapter
        assert ad._inverter_device_id == ""

        assert ad.supports_forced_charge is False
        assert ad.charge_command_configured is False, "the plan asks the same"
        sc = _sc()
        await actuate_battery(_plan_charge(), ad, controller=sc)

        rec = sc.decision_log.records()[0]
        assert (rec["new"], rec["reason_code"]) == (
            NO_CHARGE_VERB, RC.BATTERY_NO_CHARGE)
        assert calls == []
        assert ad.last_intent is None

    def test_goodwe_without_its_work_mode_select(self):
        """The same answer for GoodWe: its charge needs the work mode
        select, and nothing in setup writes it."""
        ad = GoodWeBatteryAdapter(MagicMock(), {})
        assert ad.supports_forced_charge is False
        assert ad.charge_command_configured is False

    def test_twin_goodwe_with_its_work_mode_select(self):
        ad = GoodWeBatteryAdapter(
            MagicMock(), {"inverter_work_mode_entity": "select.gw_work_mode"})
        assert ad.supports_forced_charge is True
        assert ad.charge_command_configured is True


# ─────────────────────────────────────────────────────────────────
# 3. The grid charge stays opt-in
# ─────────────────────────────────────────────────────────────────

class TestTheGridChargeIsOptIn:
    """The charge now reaches the LUNA, so it must still be one the user
    asked for: with no settings the scheduler plans no grid charge."""

    @pytest.mark.parametrize("price", [0.30, -0.05])
    def test_no_settings_no_grid_charge(self, price):
        cfg = SchedulerConfig.from_config({})
        assert cfg.enabled is False
        sched = BatteryChargeScheduler(MagicMock(), cfg)
        decision = sched.evaluate(
            current_soc=20.0, forecast_tomorrow_kwh=0.0,
            expected_consumption_kwh=10.0, off_peak_rate=0.10,
            peak_rate=0.40, current_price=price)
        assert decision.state is SchedulerState.IDLE
