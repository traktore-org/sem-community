"""#1544 — battery entities a user picked that do not do what SEM needs.

The reported home: the discharge "limit" is the power of a forced discharge
(250 W written, 780 W given), the hold option is "discharge", and the strategy
select lists none of SEM's words, yet got one every minute. Nothing said so.

Real states, a real issue registry and the real actuator; the clock of the
limit watch is the test's own.
"""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import issue_registry as ir

from custom_components.solar_energy_management.consts.role_lexicon import (
    hold_option_order,
)
from custom_components.solar_energy_management.coordinator.actuate_battery import (
    actuate_battery,
)
from custom_components.solar_energy_management.coordinator.battery_adapters import (
    limit_watch,
)
from custom_components.solar_energy_management.coordinator.battery_adapters.base import (
    BatteryControlAdapter,
)
from custom_components.solar_energy_management.coordinator.battery_adapters.force_charge import (
    ChargeCommand,
    ChargeCommandStatus,
    GoodWeChargeAdapter,
)
from custom_components.solar_energy_management.coordinator.battery_adapters.generic import (
    GenericBatteryAdapter,
)
from custom_components.solar_energy_management.coordinator.battery_adapters.hold_select import (
    hold_setup,
)
from custom_components.solar_energy_management.coordinator.charger_types import (
    BatteryDecision,
    BatteryIntent,
)
from custom_components.solar_energy_management.coordinator.coordinator import (
    SEMCoordinator,
)
from custom_components.solar_energy_management.setup_status import (
    build_setup_checklist,
)
from custom_components.solar_energy_management.utils.select_option import (
    unlisted_options,
)

DOMAIN = "solar_energy_management"
SETPOINT = "number.bat_set_discharge_power"
LARGEST = "number.bat_max_discharge_power"
FORCE = "select.bat_force_mode"
MODE = "select.bat_user_mode"
MODES = ["manual", "anti_feed", "trade_mode"]

REPORTED = {
    "battery_discharge_control_entity": SETPOINT,
    "battery_hold_select_entity": FORCE,
    "battery_hold_select_option": "discharge",
    "battery_strategy_control_entity": MODE,
    "battery_max_discharge_power": 2500,
}


class Home:
    """The battery's entities, and services that refuse what HA refuses."""

    def __init__(self, hass, config, ids=("b1",)):
        self.hass, self.config, self.writes = hass, dict(config), []
        hass.states.async_set(SETPOINT, "0", {
            "unit_of_measurement": "W", "min": 0, "max": 2500, "step": 1})
        hass.states.async_set(LARGEST, "2500", {
            "unit_of_measurement": "W", "min": 0, "max": 2500, "step": 1})
        hass.states.async_set(FORCE, "standby", {
            "options": ["standby", "charge", "discharge"]})
        hass.states.async_set(MODE, "manual", {"options": MODES})
        hass.services.async_register("number", "set_value", self._number)
        hass.services.async_register("select", "select_option", self._select)
        self.adapters = {i: GenericBatteryAdapter(
            hass, {**self.config, "battery_id": i}) for i in ids}
        for ad in self.adapters.values():
            ad._WRITE_GRACE_S = ad._WRITE_REPORT_WAIT_S = 0.0
        self.coord = c = object.__new__(SEMCoordinator)
        c.hass, c.config = hass, self.config
        c._battery_adapters, c._live_battery_ids = self.adapters, set(ids)

    @property
    def ad(self):
        return self.adapters["b1"]

    async def _number(self, call):
        eid = call.data["entity_id"]
        self.writes.append((eid, call.data["value"]))
        self.hass.states.async_set(eid, str(call.data["value"]),
                                   self.hass.states.get(eid).attributes)

    async def _select(self, call):
        eid, opt = call.data["entity_id"], call.data["option"]
        self.writes.append((eid, opt))
        old = self.hass.states.get(eid)
        if opt not in old.attributes["options"]:
            raise ServiceValidationError(f"{opt} is not valid")
        self.hass.states.async_set(eid, opt, old.attributes)

    def selects(self):
        return [w for w in self.writes if w[0].startswith("select.")]

    async def cycle(self, intent=BatteryIntent.LIMIT_DISCHARGE, limit=250.0,
                    pack=None, **kw):
        for bid, ad in self.adapters.items():
            await actuate_battery(BatteryDecision(
                battery_id=bid, intent=intent, discharge_limit_w=limit,
                discharge_power_w=2000.0, pack_w=pack), ad, **kw)
        self.coord._verify_battery_writes({})
        self.coord._check_battery_picks()

    def issues(self):
        return {i.translation_key: i.translation_placeholders
                for i in ir.async_get(self.hass).issues.values()
                if i.domain == DOMAIN}


@pytest.fixture
def clock(monkeypatch):
    now = SimpleNamespace(t=1000.0)
    monkeypatch.setattr(limit_watch, "time",
                        SimpleNamespace(monotonic=lambda: now.t))
    return now


async def _run(home, clock, minutes, watts, step=10, jitter=True, **kw):
    """``minutes`` of 10 s cycles with the pack giving ``watts``."""
    for i in range(int(minutes * 60 / step)):
        await home.cycle(pack=-(watts + (i % 3 if jitter else 0)), **kw)
        clock.t += step


# ── the reported home, end to end ────────────────────────────────────────

async def test_the_reported_home(hass, clock):
    home = Home(hass, REPORTED)
    await _run(home, clock, 8, 780)
    # one limit write, and not one write to a select
    assert home.writes == [(SETPOINT, 250.0)]
    said = home.issues()
    assert set(said) == {"battery_option_not_listed",
                         "battery_hold_option_wrong",
                         "battery_limit_not_followed"}
    assert said["battery_option_not_listed"] == {
        "entity_id": MODE, "wanted": "nom",
        "options": "manual, anti_feed, trade_mode"}
    assert said["battery_hold_option_wrong"] == {
        "entity_id": FORCE, "option": "discharge"}
    limit = said["battery_limit_not_followed"]
    assert limit["entity_id"] == SETPOINT and limit["limit"] == "250 W"
    assert limit["power"].startswith("78")


async def test_right_picks_send_the_same_and_say_nothing(hass, clock):
    home = Home(hass, {
        "battery_discharge_control_entity": LARGEST,
        "battery_strategy_control_entity": MODE,
        "battery_strategy_self_consume_value": "Anti feed",     # a label
        "battery_max_discharge_power": 2500})
    await _run(home, clock, 8, 240)
    assert home.writes == [(MODE, "anti_feed"), (LARGEST, 250.0)]
    assert home.issues() == {}


# ── A: an option the select does not list ───────────────────────────────

async def test_it_works_again_when_the_options_change(hass):
    home = Home(hass, {"battery_strategy_control_entity": MODE})
    for _ in range(3):
        await home.cycle(BatteryIntent.NORMAL)
    assert home.selects() == []
    assert "does not list 'nom'" in home.ad.last_error
    assert set(home.issues()) == {"battery_option_not_listed"}
    hass.states.async_set(MODE, "manual", {"options": [*MODES, "nom"]})
    await home.cycle(BatteryIntent.NORMAL)
    assert home.selects() == [(MODE, "nom")]
    assert home.issues() == {} and home.ad.last_error is None


async def test_a_new_pick_after_a_reload_clears_the_old_notice(hass):
    home = Home(hass, {"battery_strategy_control_entity": MODE})
    await home.cycle(BatteryIntent.NORMAL)
    assert home.issues()
    again = Home(hass, {"battery_strategy_control_entity": MODE,
                        "battery_strategy_self_consume_value": "anti_feed"})
    await again.cycle(BatteryIntent.NORMAL)
    assert again.selects() == [(MODE, "anti_feed")] and again.issues() == {}


@pytest.mark.parametrize("attrs", [{}, {"options": []}, {"options": None}])
async def test_unknown_options_are_written_as_before(hass, attrs):
    home = Home(hass, {"battery_strategy_control_entity": MODE})
    hass.states.async_set(MODE, "manual", attrs)
    sent = []

    async def _take(call):
        sent.append(call.data["option"])
    hass.services.async_register("select", "select_option", _take)
    await home.cycle(BatteryIntent.NORMAL)
    assert sent == ["nom"] and home.issues() == {}


def test_unlisted_options_needs_a_list_to_say_no(hass):
    assert unlisted_options(hass, "select.gone", "x") is None
    hass.states.async_set(MODE, "manual", {"options": MODES})
    assert unlisted_options(hass, MODE, "Trade mode") is None
    assert unlisted_options(hass, MODE, "Trade mode", exact=True) == MODES
    assert unlisted_options(hass, MODE, "nom") == MODES


async def test_the_direction_select_is_held_back_too(hass):
    home = Home(hass, {
        "battery_force_discharge_control_entity": SETPOINT,
        "battery_setpoint_model": "direction_select",
        "battery_power_direction_entity": FORCE,
        "battery_direction_discharge_value": "sell"})
    for _ in range(3):
        await home.cycle(BatteryIntent.FORCE_DISCHARGE)
    assert home.selects() == []
    assert home.issues()["battery_option_not_listed"]["wanted"] == "sell"
    # the hourly sweep of left-over Repairs keeps it (#1140)
    assert FORCE in home.coord._battery_repair_entities()


@pytest.mark.parametrize("kind", ["hold", "charge"])
async def test_a_hold_or_charge_option_that_is_gone_is_named(hass, kind):
    home = Home(hass, {f"battery_{kind}_select_entity": FORCE,
                       f"battery_{kind}_select_option": "utility"})
    await home.cycle(BatteryIntent.NORMAL, observer=True)
    assert home.issues()["battery_option_not_listed"] == {
        "entity_id": FORCE, "wanted": "utility",
        "options": "standby, charge, discharge"}


async def test_the_work_mode_charge_sends_no_unlisted_mode(hass):
    home = Home(hass, {})
    ad = GoodWeChargeAdapter(hass, {
        "inverter_work_mode_entity": MODE, "battery_target_soc_entity": LARGEST})
    out = await ad.start_forced_charge(ChargeCommand(
        target_soc=80, max_power_w=2000, duration_minutes=60))
    assert out.status is ChargeCommandStatus.FAILED and "manual" in out.message
    out = await ad.stop_forced_charge()
    assert out.status is ChargeCommandStatus.FAILED
    assert home.writes == []


async def test_the_deye_write_door_sends_no_unlisted_mode(hass):
    from custom_components.solar_energy_management.coordinator.battery_adapters.deye import (
        DeyeBatteryAdapter,
    )
    home = Home(hass, {})
    ad = DeyeBatteryAdapter(hass, {"battery_id": "b1"})
    ad._readback_delay_s = 0
    assert await ad._write_and_verify(MODE, "Zero Export", "select") is False
    assert home.writes == []
    assert await ad._write_and_verify(MODE, "trade_mode", "select") is True


# ── B: a hold option that orders the opposite ───────────────────────────

@pytest.mark.parametrize("option, order", [
    ("discharge", "discharge"), ("Discharging", "discharge"),
    ("force_discharge", "discharge"), ("ForcedDischarge", "discharge"),
    ("Force dis-charge", "discharge"), ("Manual discharge mode", "discharge"),
    ("discharge to grid", "discharge"), ("Entladen", "discharge"),
    ("décharge", "discharge"),
    ("charge", "charge"), ("Fast charging", "charge"),
    ("Charge from grid", "charge"), ("Batterie laden", "charge"),
    # a word that forbids it, or one SEM does not know: accepted
    ("no discharge", None), ("stop discharging", None),
    ("disable discharge", None), ("Discharge off", None),
    ("discharge disabled", None), ("NoDischarge", None),
    ("kein Entladen", None), ("zonder ontladen", None),
    ("nicht laden", None), ("discharge 0 %", None), ("!discharge", None),
    ("禁止 discharge", None), ("charge only", None),
    ("charge from PV", None), ("charge/discharge", None),
    ("Utility", None), ("Grid first", None), ("standby", None),
    ("manual", None), ("", None), (None, None),
])
def test_what_a_hold_option_orders(option, order):
    assert hold_option_order(option) == order


@pytest.mark.parametrize("option, held", [
    ("discharge", False), ("charge", False), ("standby", True)])
async def test_sem_holds_only_with_a_hold(hass, option, held):
    cfg = {"battery_hold_select_entity": FORCE,
           "battery_hold_select_option": option}
    home = Home(hass, cfg)
    hass.states.async_set(FORCE, "standby" if not held else "charge",
                          hass.states.get(FORCE).attributes)
    await home.cycle(limit=0.0)
    assert (hold_setup(cfg) is not None) is held
    assert home.selects() == ([(FORCE, "standby")] if held else [])
    assert ("battery_hold_option_wrong" in home.issues()) is not held
    checklist = await build_setup_checklist(hass, home.coord)
    assert checklist.get("hold_option_refused") == (None if held else option)
    gap = home.ad.discharge_limit_gap(0.0)
    if held:
        assert gap is None
    else:
        assert f"orders a {option}" in gap and gap == home.ad.last_error


async def test_a_hold_in_force_with_a_refused_option_is_put_back(hass, monkeypatch):
    """The build before held with it: after the update SEM takes it back."""
    from custom_components.solar_energy_management.coordinator.battery_adapters import (
        hold_select,
    )
    from custom_components.solar_energy_management.coordinator.battery_adapters.charge_record import (
        ForcedChargeRecord,
    )

    class Store:
        raw = None

        async def async_load(self):
            return self.raw and json.loads(self.raw)

        async def async_save(self, data):
            self.raw = json.dumps(data)

    store = Store()
    cfg = {"battery_hold_select_entity": FORCE,
           "battery_hold_select_option": "discharge"}
    home = Home(hass, {**cfg, "battery_hold_record": ForcedChargeRecord(store)})
    with monkeypatch.context() as old:
        old.setattr(hold_select, "refused_hold_option", lambda config: None)
        await home.ad.command_limit_discharge(0.0)
    assert hass.states.get(FORCE).state == "discharge"
    new = GenericBatteryAdapter(hass, {
        **cfg, "battery_id": "b1", "battery_hold_record": ForcedChargeRecord(store)})
    await new.async_adopt_running_charge()
    await new.async_adopt_running_charge()
    assert home.selects() == [(FORCE, "discharge"), (FORCE, "standby")]


async def test_a_better_hold_option_clears_the_notice(hass):
    home = Home(hass, REPORTED)
    await home.cycle()
    assert "battery_hold_option_wrong" in home.issues()
    home.config["battery_hold_select_option"] = "standby"
    await home.cycle()
    assert "battery_hold_option_wrong" not in home.issues()


# ── C: a limit the battery ignores, and every case that is not one ──────

LIMIT_ONLY = {"battery_discharge_control_entity": SETPOINT,
              "battery_max_discharge_power": 2500}


def _alarm(home):
    return "battery_limit_not_followed" in home.issues()


@pytest.fixture
def raises(monkeypatch):
    from custom_components.solar_energy_management.coordinator import repair_issues
    raised = []
    real = repair_issues.raise_battery_limit_not_followed
    monkeypatch.setattr(repair_issues, "raise_battery_limit_not_followed",
                        lambda *a, **k: (raised.append(a[1]), real(*a, **k)))
    return raised


async def test_it_is_said_once_after_minutes(hass, clock, raises):
    home = Home(hass, LIMIT_ONLY)
    await _run(home, clock, 4.5, 780)
    assert not _alarm(home)
    await _run(home, clock, 20, 780)
    assert _alarm(home) and raises == [SETPOINT]
    assert home.writes == [(SETPOINT, 250.0)]           # it changes no command


@pytest.mark.parametrize("name, minutes, watts, kw", [
    ("the limit is lifted", 0.2, 780, {"intent": BatteryIntent.NORMAL}),
    ("the limit is raised", 0.2, 780, {"limit": 1000.0}),
    ("the limit is obeyed", 5.5, 245, {}),
    ("the battery idles", 5.5, 0, {"jitter": False}),
    ("the battery charges", 5.5, -900, {}),
    ("SEM only watches", 0.2, 780, {"observer": True}),
])
async def test_it_goes_with_its_reason(hass, clock, name, minutes, watts, kw):
    home = Home(hass, LIMIT_ONLY)
    await _run(home, clock, 8, 780)
    assert _alarm(home)
    await _run(home, clock, minutes, watts, **kw)
    assert not _alarm(home), name


async def test_it_goes_when_another_entity_is_picked(hass, clock):
    home = Home(hass, LIMIT_ONLY)
    await _run(home, clock, 8, 780)
    again = Home(hass, {**LIMIT_ONLY, "battery_discharge_control_entity": LARGEST})
    await again.cycle(pack=-200.0)
    assert not _alarm(again)


async def test_it_comes_once_per_limit(hass, clock, raises):
    home = Home(hass, LIMIT_ONLY)
    for _ in range(4):                      # one evening, on and off
        await _run(home, clock, 8, 780)
        await _run(home, clock, 8, 0)
    for limit in (1000.0, 250.0) * 3:       # a limit that follows the house
        await _run(home, clock, 8, 1500, limit=limit)
    assert len(raises) == 1
    # a blind cycle that holds the limit does not lift it
    await home.cycle(BatteryIntent.NORMAL, pack=-780.0, inputs_degraded=True)
    await _run(home, clock, 8, 780)
    assert len(raises) == 1
    await home.cycle(BatteryIntent.NORMAL)
    await _run(home, clock, 8, 780)
    assert len(raises) == 2                 # the next limit


async def test_a_slow_ramp_is_no_fault_and_a_stop_above_is(hass, clock):
    home = Home(hass, LIMIT_ONLY)
    for i in range(120):                    # 2000 W to 800 W in 20 minutes
        await home.cycle(pack=-(2000.0 - 10 * i))
        clock.t += 10
    assert not _alarm(home)
    await _run(home, clock, 11, 800)
    assert _alarm(home)


async def test_a_rising_discharge_is_a_fault(hass, clock):
    home = Home(hass, LIMIT_ONLY)
    for i in range(40):
        await home.cycle(pack=-(780.0 + 10 * i))
        clock.t += 10
    assert _alarm(home)


@pytest.mark.parametrize("name, watts, kw", [
    ("under the limit", 240, {}),
    ("a backup output at limit 0", 450, {"limit": 0.0}),
    ("meter and inverter losses", 2350, {"limit": 2000.0}),
    ("a reading that stands still", 780, {"jitter": False}),
    ("watch only", 780, {"observer": True}),
    ("another party steers", 780, {"yielded": True}),
    ("no limit asked", 780, {"intent": BatteryIntent.NORMAL}),
    ("a sale", 780, {"intent": BatteryIntent.FORCE_DISCHARGE}),
])
async def test_no_false_alarm(hass, clock, name, watts, kw):
    home = Home(hass, LIMIT_ONLY)
    await home.cycle(limit=kw.get("limit", 250.0))      # the limit is written
    await _run(home, clock, 20, watts, **kw)
    assert not _alarm(home), name


async def test_a_new_lower_limit_starts_the_count_again(hass, clock):
    home = Home(hass, LIMIT_ONLY)
    # each limit is followed only after 3 minutes
    for limit in (1500.0, 1000.0, 500.0, 0.0):
        await _run(home, clock, 4, 2300, limit=limit)
    assert not _alarm(home)


async def test_a_raised_limit_does_not_excuse_the_battery(hass, clock):
    home = Home(hass, LIMIT_ONLY)
    await _run(home, clock, 3, 2400, limit=250.0)
    await _run(home, clock, 4, 2400, limit=1000.0)
    assert _alarm(home)


@pytest.mark.parametrize("unit", ["%", "A"])
async def test_a_limit_in_percent_or_amps_is_not_judged(hass, clock, unit):
    home = Home(hass, LIMIT_ONLY)
    hass.states.async_set(SETPOINT, "100", {
        "unit_of_measurement": unit, "min": 0, "max": 100, "step": 1})
    await _run(home, clock, 10, 2400)
    assert not _alarm(home)


async def test_an_entity_that_shows_another_value_is_not_judged(hass, clock):
    home = Home(hass, LIMIT_ONLY)
    await home.cycle()
    hass.states.async_set(SETPOINT, "100",
                          hass.states.get(SETPOINT).attributes)
    await _run(home, clock, 10, 780)
    assert not _alarm(home)


async def test_a_limit_of_zero_that_is_ignored_is_said(hass, clock):
    home = Home(hass, LIMIT_ONLY)
    await _run(home, clock, 8, 780, limit=0.0)
    assert _alarm(home)


POWER = "sensor.bat_power"


@pytest.mark.parametrize("sign", ["two read", "two rows", "a sum helper", None])
async def test_one_sensor_over_several_batteries_raises_nothing(hass, clock, sign):
    """Two batteries, each kept to 1000 W, read 2000 W on one sensor."""
    home = Home(hass, LIMIT_ONLY, ids=("b1", "b2") if sign == "two read" else ("b1",))
    hass.states.async_set(POWER, "-2000", {
        "entity_id": ["sensor.a", "sensor.b"] if sign == "a sum helper" else ["sensor.a"]})
    rows = ["sensor.e1", "sensor.e2"] if sign == "two rows" else ["sensor.e1"]
    home.coord._sensor_reader = SimpleNamespace(
        _energy_dashboard_config=SimpleNamespace(
            battery_power_list=[POWER], battery_power_pairs=[],
            battery_charge_energy_list=rows,
            battery_discharge_energy_list=rows))
    await _run(home, clock, 10, 2000, limit=1000.0)
    assert _alarm(home) is (sign is None)


async def test_no_reading_keeps_the_count_and_adds_none(hass, clock):
    home = Home(hass, LIMIT_ONLY)
    await _run(home, clock, 3, 780)
    for _ in range(60):
        await home.cycle(pack=None)
    assert not _alarm(home)
    await _run(home, clock, 3, 780)
    assert _alarm(home)


@pytest.mark.parametrize("gone", ["the entity shows another value", "no battery reading"])
async def test_it_goes_when_nobody_can_say_any_more(hass, clock, raises, gone):
    home = Home(hass, LIMIT_ONLY)
    await _run(home, clock, 8, 780)
    assert _alarm(home)

    async def _blind(minutes):
        for _ in range(int(minutes * 6)):
            if gone.startswith("the entity"):
                hass.states.async_set(SETPOINT, "900",
                                      hass.states.get(SETPOINT).attributes)
                await home.cycle(pack=-780.0)
            else:
                await home.cycle(pack=None)
            clock.t += 10
    await _blind(1)
    assert _alarm(home), "a short gap says nothing"
    await _blind(6)
    assert not _alarm(home)
    assert len(raises) == 1


# ── the words ────────────────────────────────────────────────────────────

ROOT = Path(__file__).resolve().parents[1]
KEYS = {"battery_option_not_listed": {"entity_id", "wanted", "options"},
        "battery_hold_option_wrong": {"entity_id", "option"},
        "battery_limit_not_followed": {"entity_id", "limit", "power"}}


@pytest.mark.parametrize("path", sorted((ROOT / "translations").glob("*.json")),
                         ids=lambda p: p.stem)
def test_every_language_names_what_is_wrong(path):
    issues = json.loads(path.read_text(encoding="utf-8"))["issues"]
    english = json.loads((ROOT / "strings.json").read_text(encoding="utf-8"))["issues"]
    for key, names in KEYS.items():
        text = issues[key]["title"] + issues[key]["description"]
        assert all("{" + n + "}" in text for n in names), key
        if path.stem != "en":
            assert issues[key]["description"] != english[key]["description"]


def test_every_adapter_has_the_checks():
    for name in ("select_misfits", "limit_ignored"):
        assert callable(getattr(BatteryControlAdapter, name))
