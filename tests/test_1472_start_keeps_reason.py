"""#1472 — the start row in "Decisions today" says WHY the car starts.

PROD 06.12 07:00: the row read "charge changed 2× (8–10 A) — SEM starts charging
the car." The decision that asked for the charge said "no later hour is cheaper",
and the car day had just rolled over at the Charge-by time — both lost, because
the stability filter's start step replaced the reason code with ``charger_start``.

Rules pinned here:
* the start (and its start-up kick) keeps the reason code and params of the
  decision that asked for the charge; ``charger_start`` only when it has none;
* a charger START recorded soon after the car day rolled over carries
  ``new_car_day`` (and the kWh still to go when known); a step or a stop does not.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock

from custom_components.solar_energy_management.coordinator import reason_codes as RC
from custom_components.solar_energy_management.coordinator.charge_stability import (
    ChargeStability,
)
from custom_components.solar_energy_management.coordinator.charger_types import (
    ChargerDecision,
    ChargerEnergy,
    ChargerIntent,
    ChargerPower,
    ChargerView,
    FleetContext,
)
from custom_components.solar_energy_management.coordinator.decision_log import (
    KIND_CHARGER,
    DecisionLog,
)

T0 = datetime(2026, 12, 6, 7, 0, tzinfo=timezone.utc)


class FakeAdapter:
    def __init__(self, min_current_a=6):
        self.last_intent = None
        self.min_current_a = min_current_a

    def actual_charging(self, power):
        return power.power_w > 500.0


def _view(power_w=0.0):
    return ChargerView(
        power=ChargerPower(charger_id="wb", power_w=power_w, connected=True,
                           charging=power_w > 500),
        energy=ChargerEnergy(charger_id="wb"),
        mode="solar_only",
        config={"ev_min_current": 6, "ev_phases": 3, "ev_voltage": 230,
                "ev_max_current": 16},
        fleet=FleetContext(is_night=False, solar_w=3000.0, min_solar_w=200.0,
                           tariff_level=None, battery_soc=90.0, buffer_soc=70.0,
                           home_w=0.0),
    )


def _charge(code="", params=None, amps=8):
    return ChargerDecision(
        charger_id="wb", mode="solar_only", intent=ChargerIntent.CHARGE_AT_AMPS,
        commanded_amps=amps, budget_w=4500.0, reason="decide: charge",
        reason_code=code, reason_params=dict(params or {}),
    )


def _start(decision):
    st = ChargeStability()
    d = None
    for t in (0.0, 30.0, 61.0):
        d = st.filter(decision, _view(), FakeAdapter(),
                      enable_delay_s=60, disable_delay_s=300, now_ts=t)
    return st, d


class TestTheStartKeepsTheReason:
    def test_the_start_keeps_the_asking_decisions_code(self):
        _, d = _start(_charge(RC.CHARGER_SUN, {"kwh": 4.0}))
        assert d.intent is ChargerIntent.CHARGE_AT_AMPS
        assert "starting at" in d.reason          # the ladder still says what it does
        assert d.reason_code == RC.CHARGER_SUN
        assert d.reason_params == {"kwh": 4.0}

    def test_no_code_still_reads_charger_start(self):
        _, d = _start(_charge(""))
        assert d.reason_code == RC.CHARGER_START

    def test_the_start_up_kick_keeps_the_code_too(self):
        st, d = _start(_charge(RC.CHARGER_SUN))
        assert d.intent is ChargerIntent.CHARGE_AT_AMPS
        # the car does not draw yet: the ladder kicks — still for the same reason
        running = FakeAdapter()
        running.last_intent = ChargerIntent.CHARGE_AT_AMPS   # the start went out
        kicks = []
        for t in (90.0, 150.0, 210.0):
            d = st.filter(_charge(RC.CHARGER_SUN, amps=16), _view(power_w=0.0),
                          running, enable_delay_s=60,
                          disable_delay_s=300, now_ts=t)
            if "trying" in d.reason:
                kicks.append(d)
        assert kicks, "the ladder kicked the current up"
        assert all(k.reason_code == RC.CHARGER_SUN for k in kicks)


def _log():
    hass = MagicMock()
    hass.bus.async_fire = MagicMock()
    return DecisionLog(hass)


def _rec(log, verb, value=None, now=T0, code=RC.CHARGER_SUN):
    return log.record(device_id="wb", kind=KIND_CHARGER, verb=verb, value=value,
                      reason_code=code, text="why", now=now,
                      quiet_first_rest=False)


class TestANewCarDayIsSaid:
    def test_a_start_right_after_the_rollover_says_new_car_day(self):
        log = _log()
        log.set_car_day(T0 - timedelta(minutes=1), {"wb": 20.0})
        _rec(log, "stop", now=T0 - timedelta(minutes=2))
        rec = _rec(log, "charge", 8.0, now=T0)
        assert rec.params.get("new_car_day") is True
        assert rec.params.get("need_kwh") == 20.0
        assert rec.reason_code == RC.CHARGER_SUN     # the reason itself stays

    def test_a_start_long_after_the_rollover_does_not(self):
        log = _log()
        log.set_car_day(T0 - timedelta(hours=3), {"wb": 20.0})
        _rec(log, "stop", now=T0 - timedelta(minutes=2))
        rec = _rec(log, "charge", 8.0, now=T0)
        assert "new_car_day" not in rec.params

    def test_a_step_or_a_stop_after_the_rollover_does_not(self):
        log = _log()
        log.set_car_day(T0 - timedelta(minutes=1), {"wb": 20.0})
        _rec(log, "charge", 8.0, now=T0 - timedelta(minutes=2))
        step = _rec(log, "charge", 10.0, now=T0)
        stop = _rec(log, "stop", now=T0 + timedelta(minutes=1))
        assert "new_car_day" not in step.params
        assert "new_car_day" not in stop.params

    def test_no_known_need_still_says_new_car_day(self):
        log = _log()
        log.set_car_day(T0 - timedelta(minutes=1), {})
        _rec(log, "stop", now=T0 - timedelta(minutes=2))
        rec = _rec(log, "charge", 8.0, now=T0)
        assert rec.params.get("new_car_day") is True
        assert "need_kwh" not in rec.params

    def test_no_rollover_known_says_nothing(self):
        log = _log()
        _rec(log, "stop", now=T0 - timedelta(minutes=2))
        rec = _rec(log, "charge", 8.0, now=T0)
        assert "new_car_day" not in rec.params
