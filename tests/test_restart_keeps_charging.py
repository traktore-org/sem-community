"""(#1538) A restart does not stop a car that charges.

Production, 23.12: the car charged at 8 A by day in Sun + tariff, because no
hour before the deadline was cheaper. Home Assistant restarted. SEM's first
cycle read the sun as 0 W, the battery level as unknown and had no plan yet,
so the day rule answered "sun only, too little sun" and SEM stopped the car.

These tests run the REAL cycle (``CycleRig``): real devices, adapters,
reconcilers and send seam. ``_start`` is a restart: a new coordinator that has
only what the store kept. Before the change every "is left" test here fails
with a ``keba.disable``.
"""
from __future__ import annotations

import json
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from custom_components.solar_energy_management.coordinator import plan_override
from custom_components.solar_energy_management.coordinator.coordinator import (
    FORECAST_PLAN_WAIT_S,
)
from custom_components.solar_energy_management.coordinator.thin_sun import (
    ThinSunRefs,
    refs_from_store,
    refs_to_store,
)

from .cycle_rig import CycleRig

DAY = datetime(2026, 12, 23, 11, 0, tzinfo=timezone.utc)
NIGHT = datetime(2026, 12, 23, 23, 30, tzinfo=timezone.utc)

HOUSE = {
    "solar_production_sensor": "sensor.solar",
    "grid_power_sensor": "sensor.grid",
    "battery_power_sensor": "sensor.batt",
    "battery_soc_sensor": "sensor.soc",
    "battery_capacity_kwh": 15.0, "battery_reserve_soc": 20,
    "electricity_import_rate": 0.30, "electricity_export_rate": 0.075,
}
DARK = {"sensor.solar": "unavailable", "sensor.grid": "unavailable",
        "sensor.batt": "unavailable", "sensor.soc": "unknown"}
READ = {"sensor.solar": 600.0, "sensor.grid": -5900.0,
        "sensor.batt": 0.0, "sensor.soc": 50.0}


@pytest.fixture(autouse=True)
def _no_sleep(monkeypatch):
    """The clock stands still, so a sleep in a device never ends."""
    from custom_components.solar_energy_management.devices import base

    async def _now(*a, **k):
        return None
    monkeypatch.setattr(base.asyncio, "sleep", _now)


def _charger(cid="keba", mode="min_plus_solar", **kw):
    return {"id": cid, "name": cid, "ev_min_current": 6, "ev_max_current": 16,
            "ev_phases": 3, "ev_voltage": 230,
            "charger_service": "keba.set_current", "global_services": True,
            "ev_charger_service": "keba.set_current",
            "ev_connected_sensor": f"binary_sensor.{cid}_plug",
            "ev_power_sensor": f"sensor.{cid}_power",
            "ev_charging_power_sensor": f"sensor.{cid}_power",
            "charge_mode": mode, "ev_target_type": "kwh",
            "daily_ev_target": 20, **kw}


class Box:
    """One wallbox on the wire: what it offers follows the calls."""

    def __init__(self, rig, cid, amps):
        self.rig, self.cid, self.amps, self.on = rig, cid, amps, amps > 0
        self.plugged, self.dark, self.seen = True, False, 0

    @property
    def watts(self):
        return self.amps * 690.0 if self.on and self.plugged else 0.0

    def follow(self, calls):
        for domain, service, data in calls:
            mine = self.cid in str(data.get("entity_id", ""))
            if domain == "keba" and self.cid == "keba":
                if service == "disable":
                    self.on = False
                elif service == "enable":
                    self.on = True
                elif service == "set_current":
                    self.amps = int(data["current"])
            elif mine and service == "turn_off":
                self.on = False
            elif mine and service == "turn_on":
                self.on = True
            elif mine and service == "set_value":
                self.amps = int(data["value"])


class _Store:
    """Keeps the session rows, through JSON as the real store does."""

    rows: dict = {}
    flushed = 0

    def set_ev_session_state(self, state):
        self.rows = json.loads(json.dumps(state))["chargers"]


class House:
    def __init__(self, freezer, start, chargers, *, saved, amps, config=None,
                 is_night=False, real_plan=False):
        self.freezer, self.t = freezer, start
        freezer.move_to(start)
        self.rig = CycleRig(config={**HOUSE, **(config or {})}, chargers=chargers)
        self.c = self.rig.coord
        self.c._runtimes_restored = True
        self.c.time_manager.is_night_mode = lambda *a, **k: is_night
        # what ``_restore_ev_session_state`` finds, before a charger exists
        for c in chargers:
            wait = (saved.get(c["id"]) or {}).get("wait")
            if wait and wait["asked"] is None:
                wait["asked"] = _asked(c)
        devices, self.c._ev_devices = self.c._ev_devices, {}
        self.c._storage = SimpleNamespace(
            get_ev_session_state=lambda: {"chargers": saved} if saved else {})
        self.c._restore_ev_session_state()
        self.c._storage, self.store = None, _Store()

        async def _flush():
            self.store.flushed += 1
        self.c._flush_guard_stops = _flush
        self.c._ev_devices = devices
        self.boxes = {c["id"]: Box(self.rig, c["id"], amps.get(c["id"], 0))
                      for c in chargers}
        for cid in self.boxes:
            if cid != "keba":
                self.c._ev_devices[cid].start_stop_entity = f"switch.{cid}"
        self.values = dict(DARK)
        self.sent = 0
        if not real_plan:
            self.c._energy_plan_tick = lambda *a, **k: None

    async def cycle(self, n=1, **values):
        self.values.update({k.replace("__", "."): v for k, v in values.items()})
        for _ in range(n):
            states = dict(self.values)
            for cid, box in self.boxes.items():
                states[f"sensor.{cid}_power"] = (
                    "unavailable" if box.dark else box.watts)
                states[f"binary_sensor.{cid}_plug"] = (
                    "unavailable" if box.dark == "all" else "on" if box.plugged else "off")
                if cid != "keba":
                    states[f"switch.{cid}"] = "on" if box.on else "off"
                    states[f"number.{cid}_current"] = box.amps
            await self.rig.tick(**states)
            self.c._storage = self.store
            self.c._save_ev_session_state()
            self.c._storage = None
            new = self.rig.calls[self.sent:]
            self.sent = len(self.rig.calls)
            for box in self.boxes.values():
                box.follow(new)
            self.t += timedelta(seconds=10)
            self.freezer.move_to(self.t)

    def reads(self):
        self.values.update(READ)

    def plan(self, *, now_block=True, cid="keba", price=0.30):
        """The plan of this day: a grid block for the car, now or later."""
        start = self.t - timedelta(minutes=5) if now_block else self.t + timedelta(hours=4)
        end = start + timedelta(hours=3)
        slots = [{"start": (self.t + timedelta(hours=n)).isoformat(),
                  "end": (self.t + timedelta(hours=n + 1)).isoformat()}
                 for n in range(20)]
        self.c._shadow_plan_date = date(2026, 12, 24)
        self.c._energy_plan_actuation = True
        self.c._energy_plan_shadow = {
            "computed_at": self.t.isoformat(),
            "night_end": (self.t + timedelta(hours=9)).isoformat(),
            "demands": [{"id": f"ev:{cid}", "status": "fits"}],
            "slots": slots,
            "blocks": [{"id": f"ev:{cid}", "start": start.isoformat(),
                        "end": end.isoformat(), "reason": "grid",
                        "power_w": 11040.0}]}
        self.c._thin_sun_refs = {cid: ThinSunRefs(
            dark=((self.t + timedelta(hours=8), price),), forecast_known=True)}

    def services(self, cid="keba"):
        if cid == "keba":
            return [s for d, s, _ in self.rig.calls if d == "keba"]
        return [s for _, s, data in self.rig.calls
                if cid in str(data.get("entity_id", ""))]

    def currents(self):
        return [int(d["current"]) for _, s, d in self.rig.calls
                if s == "set_current"]


def _asked(charger):
    return [charger["charge_mode"], "kwh", None, charger["daily_ev_target"],
            None, None, None]


def _saved(amps=8, active=True, since=None, asked=None):
    """A session row as this version writes it; ``asked`` None = the same
    mode and target as after the start (``House`` fills it in)."""
    return {"session_active": active, "current_setpoint": float(amps),
            "wait": {"since": since, "asked": asked}}


def _start(freezer, *, mode="min_plus_solar", at=DAY, night=False, amps=8,
           active=True, **kw):
    return House(freezer, at, [_charger(mode=mode)], amps={"keba": amps},
                 saved={"keba": _saved(amps, active)}, is_night=night, **kw)


class TestTheReportedMorning:
    async def test_the_car_charges_on_through_the_restart(self, freezer):
        h = _start(freezer)
        await h.cycle(6)                      # nothing reads, no plan
        assert "disable" not in h.services()
        assert set(h.currents()) == {8}
        h.reads()
        await h.cycle(6)                      # sensors read, still no plan
        assert "disable" not in h.services()
        assert set(h.currents()) == {8}
        h.plan()                              # "no cheaper hour": charge now
        await h.cycle(30)
        assert "disable" not in h.services()
        assert h.boxes["keba"].watts > 0
        assert max(h.currents()) == 8
        assert "authorize" not in h.services()

    async def test_no_start_sequence_on_a_running_car(self, freezer):
        """Some cars are started with an off and on. Not one that runs."""
        h = _start(freezer)
        h.c._ev_devices["keba"].needs_pilot_cycle = True
        await h.cycle(3)
        assert not {"disable", "enable", "set_energy"} & set(h.services())

    async def test_the_keep_alive_goes_on(self, freezer):
        h = _start(freezer)
        await h.cycle(50)
        gap = h.c._ev_devices["keba"].watchdog_refresh_interval_s
        assert len(h.currents()) >= int(490 / max(gap, 10.0))
        assert gap < 600                      # the box's own failsafe

    async def test_a_plan_that_says_later_stops_it(self, freezer):
        h = _start(freezer)
        await h.cycle(6)
        h.reads()
        h.plan(now_block=False, price=0.10)   # a cheaper hour comes
        await h.cycle(30)
        assert h.boxes["keba"].watts == 0

    async def test_with_the_real_plan(self, freezer):
        """The tick and the packer of the real cycle: on one price the plan
        books the car now, and the car never stopped."""
        h = _start(freezer, real_plan=True)
        h.c._energy_plan_actuation = True
        h.c._forecast_reader.installed_answer = lambda: False
        await h.cycle(4)
        assert h.c._shadow_plan_date is None
        h.reads()
        await h.cycle(25)
        assert h.c._shadow_plan_date is not None
        assert h.c._restart_holds["keba"].done
        assert "disable" not in h.services()
        assert "no cheaper hour" in h.c._strategy_per_charger["keba"]

    async def test_a_restored_plan_drives_the_car(self, freezer):
        """The plan from before the restart comes back with the hours it
        was compared with, so its block now is worth something."""
        before = _start(freezer)
        before.plan()
        state = json.loads(json.dumps({
            "plan": before.c._energy_plan_shadow, "period": "2026-12-24",
            "sig": [], "day_refs": refs_to_store(before.c._thin_sun_refs)}))
        h = _start(freezer)
        h.c._restore_energy_plan(state)
        await h.cycle(4)
        h.reads()
        await h.cycle(25)
        assert "disable" not in h.services()
        assert "no cheaper hour" in h.c._strategy_per_charger["keba"]

    async def test_the_state_says_why(self, freezer):
        h = _start(freezer)
        await h.cycle(2)
        said = h.c._strategy_per_charger["keba"]
        assert said.startswith("restart:") and "8A" in said


class TestTheWaitEnds:
    @pytest.mark.parametrize("active", [True, False])
    async def test_sensors_that_never_come(self, freezer, active):
        """Held to ten minutes of uptime, not longer: then as always."""
        h = _start(freezer, active=active)
        await h.cycle(int(FORECAST_PLAN_WAIT_S / 10) - 1)
        assert "disable" not in h.services()
        assert set(h.currents()) == ({8} if active else set())
        await h.cycle(6)
        assert "disable" in h.services()
        assert h.boxes["keba"].watts == 0

    async def test_a_charge_sem_did_not_start_stops_with_the_wait(self, freezer):
        """No stop delay for it: that delay is for SEM's own sessions."""
        h = _start(freezer, active=False, mode="solar_only")
        await h.cycle(5)
        assert h.rig.calls == []
        h.reads()                             # a first level waits for a second
        await h.cycle(8)
        assert "disable" in h.services()

    async def test_no_record_no_wait(self, freezer):
        """A first install: no session before the start is known."""
        h = House(freezer, DAY, [_charger()], amps={"keba": 8}, saved={})
        await h.cycle(6)
        assert "disable" in h.services()

    async def test_it_does_not_come_back(self, freezer):
        h = _start(freezer)
        await h.cycle(3)
        h.reads()
        h.plan()
        await h.cycle(3)
        h.c._shadow_plan_date = None
        assert h.c._restart_holds["keba"].done
        await h.cycle(3)
        assert not h.c._strategy_per_charger["keba"].startswith("restart:")


class TestTheWaitIsOne:
    async def _reload(self, freezer, h, **kw):
        """The next start: what the last one stored, the box as it stands."""
        box = h.boxes["keba"]
        return House(freezer, h.t, [_charger(**kw)], saved=h.store.rows,
                     amps={"keba": box.amps if box.on else 0})

    async def test_reloads_do_not_begin_it_again(self, freezer):
        h, wrote = _start(freezer), []
        for _ in range(5):                    # every 5 minutes, all dark
            await h.cycle(30)
            wrote.append(len([a for a in h.currents() if a]))
            h = await self._reload(freezer, h)
        await h.cycle(6)
        assert wrote[0] and wrote[1] and wrote[2:] == [0, 0, 0]
        assert h.boxes["keba"].watts == 0

    async def test_the_start_of_it_is_on_disk_at_once(self, freezer):
        h = _start(freezer)
        await h.cycle(1)
        assert h.store.flushed == 1
        assert h.store.rows["keba"]["wait"]["since"] == DAY.timestamp()

    async def test_free_again_once_sem_decides_to_charge(self, freezer):
        h = _start(freezer)
        await h.cycle(3)
        h.reads()
        h.plan()
        await h.cycle(4)
        assert h.store.rows["keba"]["wait"]["since"] is None
        h.t += timedelta(hours=1)
        h = await self._reload(freezer, h)
        await h.cycle(6)
        assert "disable" not in h.services() and set(h.currents()) == {8}

    async def test_a_restart_before_the_box_reads_keeps_the_row(self, freezer):
        h = _start(freezer)
        h.boxes["keba"].dark = "all"
        await h.cycle(2)
        h = await self._reload(freezer, h)
        await h.cycle(6)
        assert set(h.currents()) == {8} and "disable" not in h.services()

    @pytest.mark.parametrize("since", [
        DAY.timestamp() + 3600, DAY.timestamp() - 700, "x"])
    async def test_a_clock_that_jumped_ends_it(self, freezer, since):
        h = House(freezer, DAY, [_charger()], amps={"keba": 8},
                  saved={"keba": _saved(since=since)})
        await h.cycle(6)
        assert "disable" in h.services()

    @pytest.mark.parametrize("change", [
        {"mode": "solar_only"}, {"daily_ev_target": 30}])
    async def test_a_mode_or_target_saved_with_a_reload(self, freezer, change):
        h = _start(freezer)
        await h.cycle(3)
        h = await self._reload(freezer, h, **change)
        await h.cycle(6)
        assert "disable" in h.services()


class TestOtherVersions:
    async def test_a_row_of_an_older_sem_is_not_held(self, freezer):
        """Older rows, and a store from before ``chargers``: as before."""
        old = {"session_active": True, "current_setpoint": 8.0}
        for saved in ({"keba": old}, {}):
            h = House(freezer, DAY, [_charger()], amps={"keba": 8}, saved=saved)
            await h.cycle(6)
            assert "disable" in h.services()

    async def test_back_to_the_older_version_and_forward(self, freezer):
        h = _start(freezer)
        await h.cycle(3)
        row = h.store.rows["keba"]
        # what the older one reads is there, in its own shape
        assert row["session_active"] is True and row["current_setpoint"] == 8.0
        older = {k: v for k, v in row.items() if k != "wait"}   # …and writes
        h = House(freezer, h.t, [_charger()], amps={"keba": 8},
                  saved={"keba": older})
        await h.cycle(6)
        assert "disable" in h.services()
        assert h.store.rows["keba"]["wait"]["since"] is None

    async def test_a_plan_stored_without_its_hours(self, freezer):
        """No price hours: nothing will bring them, so nothing waits."""
        before = _start(freezer)
        before.plan()
        h = _start(freezer)
        h.c._restore_energy_plan({"plan": before.c._energy_plan_shadow,
                                  "period": "2026-12-24", "sig": []})
        h.reads()
        await h.cycle(8)
        assert h.c._restart_holds["keba"].done
        await h.cycle(20)                     # SEM's usual stop delay
        assert "disable" in h.services()


class TestTheHouseBattery:
    async def test_it_may_not_feed_the_car(self, freezer):
        """Level unknown or 10 %, 5 kW out of the battery: no hold."""
        for soc in ("unknown", 10.0):
            h = _start(freezer)
            h.values.update({"sensor.batt": -5000.0, "sensor.soc": soc})
            await h.cycle(6)
            assert "disable" in h.services()

    async def test_it_starts_to_during_the_wait(self, freezer):
        h = _start(freezer)
        await h.cycle(4)
        assert "disable" not in h.services()
        await h.cycle(6, **{"sensor.batt": -5000.0})
        assert "disable" in h.services()

    async def test_the_house_load_alone_ends_nothing(self, freezer):
        h = _start(freezer)
        h.reads()
        await h.cycle(6, **{"sensor.batt": -800.0, "sensor.grid": -5520.0,
                            "sensor.solar": 0.0})
        assert "disable" not in h.services()

    async def test_the_battery_is_kept_at_the_house_load(self, freezer):
        from custom_components.solar_energy_management.coordinator.coordinator import (
            _no_cheaper_driving,
        )
        h = _start(freezer)
        await h.cycle(2)
        assert _no_cheaper_driving(h.c) == {"keba"}
        h.reads()
        h.plan(now_block=False)
        await h.cycle(3)
        assert _no_cheaper_driving(h.c) == set()


class TestTheOtherModes:
    async def test_sun_only_waits_for_the_sensors_not_the_plan(self, freezer):
        h = _start(freezer, mode="solar_only")
        await h.cycle(6)
        assert set(h.currents()) == {8}
        await h.cycle(12, **{"sensor.solar": 9000.0, "sensor.grid": 3000.0,
                             "sensor.batt": 0.0, "sensor.soc": 95.0})
        assert "disable" not in h.services()
        assert h.c._restart_holds["keba"].done

    async def test_full_power_waits_for_nothing(self, freezer):
        h = _start(freezer, mode="always_max")
        await h.cycle(1)
        assert h.currents() == [16]

    async def test_night_before_the_plan_no_step_up(self, freezer):
        h = _start(freezer, at=NIGHT, night=True, config={"daily_ev_target": 20})
        h.c._energy_plan_actuation = True
        h.reads()
        await h.cycle(5)
        assert set(h.currents()) == {8}
        assert "disable" not in h.services()

    async def test_night_between_the_planned_hours(self, freezer):
        """The restored plan stands: it says "later", so the car stops as
        always, and does not run on in the gap."""
        h = _start(freezer, at=NIGHT, night=True)
        h.reads()
        h.plan(now_block=False)
        await h.cycle(8)
        assert "disable" in h.services()
        assert h.boxes["keba"].watts == 0

    async def test_night_gap_with_the_plan_late(self, freezer):
        h = _start(freezer, at=NIGHT, night=True, active=False)
        h.reads()
        h.c._energy_plan_actuation = True
        await h.cycle(4)
        assert "disable" not in h.services()
        h.plan(now_block=False)
        await h.cycle(5)
        assert h.boxes["keba"].watts == 0

    async def test_the_real_night_plan_between_its_hours(self, freezer):
        """The plan is made by the real tick and packer: the cheap hours are
        02:00-06:00, and the restart is at 23:30. Before the plan the car is
        left as it is; once made, SEM stops it until the cheap hours."""
        def price(when):
            return 0.10 if 2 <= when.hour < 6 else 0.40
        h = House(freezer, NIGHT, [_charger(mode="solar_plus_cheap",
                                            daily_ev_target=8)],
                  amps={"keba": 8}, saved={"keba": _saved()}, is_night=True,
                  real_plan=True)
        h.c._energy_plan_actuation = True
        h.c._forecast_reader.installed_answer = lambda: False
        h.c._tariff_provider.get_price_at = price
        await h.cycle(4)
        assert h.c._shadow_plan_date is None
        assert "disable" not in h.services() and set(h.currents()) == {8}
        h.reads()
        await h.cycle(8)
        blocks = [b for b in h.c._energy_plan_shadow["blocks"]
                  if b["id"] == "ev:keba"]
        assert blocks and min(b["start"] for b in blocks) > h.t.isoformat()
        assert "disable" in h.services()

    async def test_night_sun_only_is_stopped_at_once(self, freezer):
        """No grid charge at night in this mode: no input can change that."""
        h = House(freezer, NIGHT, [_charger(mode="solar_only", daily_ev_target=0)],
                  amps={"keba": 8}, saved={"keba": _saved()}, is_night=True)
        await h.cycle(6)
        assert "disable" in h.services()


class TestWhatActsAtOnce:
    async def _held(self, freezer, **kw):
        h = _start(freezer, **kw)
        await h.cycle(3)
        assert "disable" not in h.services()
        return h

    async def test_off(self, freezer):
        h = await self._held(freezer)
        h.c.config["ev_chargers"][0]["charge_mode"] = "off"
        await h.cycle(1)
        assert "disable" in h.services()

    async def test_a_skip(self, freezer):
        h = await self._held(freezer)
        now = h.t
        h.c._plan_overrides = {"keba": plan_override.PlanOverride(
            device_id="keba", action="skip",
            expires_at=now + timedelta(hours=8))}
        await h.cycle(5)
        assert "disable" in h.services()

    async def test_another_mode_picked(self, freezer):
        h = await self._held(freezer)
        h.c.config["ev_chargers"][0]["charge_mode"] = "solar_only"
        await h.cycle(1)
        assert h.c._restart_holds["keba"].done

    async def test_a_peak_emergency(self, freezer, monkeypatch):
        h = await self._held(freezer)
        orig = h.c._build_fleet_cycle_state

        def _emergency(*a, **k):
            from dataclasses import replace
            return replace(orig(*a, **k), peak_state="emergency")
        monkeypatch.setattr(h.c, "_build_fleet_cycle_state", _emergency)
        h.c._ev_devices["keba"]._last_write_at = 0.0
        await h.cycle(5)
        assert "disable" in h.services()

    async def test_a_peak_limit_lowers_it(self, freezer, monkeypatch):
        h = await self._held(freezer)
        orig = h.c._build_fleet_cycle_state

        def _shed(*a, **k):
            from dataclasses import replace
            return replace(orig(*a, **k), peak_state="shedding")
        monkeypatch.setattr(h.c, "_build_fleet_cycle_state", _shed)
        await h.cycle(1)
        assert h.currents()[-1] == 6

    async def test_the_phase_guard(self, freezer, monkeypatch):
        from custom_components.solar_energy_management.coordinator import (
            active_phase_guard as guard,
        )
        from custom_components.solar_energy_management.coordinator.charger_types import (
            ChargerIntent, rewrite,
        )
        h = await self._held(freezer)
        monkeypatch.setattr(
            guard, "filter_charger_decision",
            lambda host, d, **k: rewrite(
                d, intent=ChargerIntent.DISABLE, commanded_amps=0,
                safety_stop=True, reason_code="charger_phase_stop"))
        await h.cycle(1)
        assert "disable" in h.services()

    async def test_a_target_already_reached(self, freezer):
        h = await self._held(freezer)
        h.c._calculate_remaining_need = lambda *a, **k: 0.0
        await h.cycle(5)
        assert "disable" in h.services()

    async def test_a_car_that_left(self, freezer):
        h = await self._held(freezer)
        h.boxes["keba"].plugged = False
        n = len(h.currents())
        await h.cycle(12)
        assert h.boxes["keba"].watts == 0
        # one more while the smoothed power still shows the draw
        assert len([a for a in h.currents()[n:] if a]) <= 1

    async def test_another_party(self, freezer):
        h = House(freezer, DAY, [_charger(external_control_mode="yield")],
                  amps={"keba": 8}, saved={"keba": _saved()})
        await h.cycle(6)
        assert h.rig.calls == []

    async def test_observer_mode_sends_nothing(self, freezer):
        h = _start(freezer)
        h.c._observer_mode = True
        await h.cycle(6)
        assert h.rig.calls == []

    async def test_a_stop_at_the_box_is_not_undone(self, freezer):
        h = House(freezer, DAY, [_two("go", 1)], amps={"go": 10},
                  saved={"go": _saved(10)})
        await h.cycle(3)
        assert h.boxes["go"].watts > 0
        h.boxes["go"].on = False              # the user, in the box's app
        await h.cycle(12)
        assert "turn_on" not in h.services("go")


def _two(cid, priority, mode="min_plus_solar"):
    c = _charger(cid, mode, priority=priority)
    for key in ("charger_service", "ev_charger_service", "global_services"):
        c.pop(key)
    return {**c, "ev_current_control_entity": f"number.{cid}_current"}


class TestTwoChargers:
    async def test_each_on_its_own(self, freezer):
        """The one that charges is left at its own current; the idle one
        gets nothing; Off on one leaves the other."""
        h = House(freezer, DAY, [_two("left", 1), _two("right", 2),],
                  amps={"left": 10, "right": 0},
                  saved={"left": _saved(10), "right": _saved(0, False)})
        await h.cycle(6)
        assert h.boxes["left"].watts == 6900.0
        assert "turn_off" not in h.services("left")
        assert h.services("right") == []
        assert h.boxes["right"].watts == 0

    async def test_two_that_charge_two_currents(self, freezer):
        h = House(freezer, DAY, [_two("left", 1), _two("right", 2)],
                  amps={"left": 10, "right": 7},
                  saved={"left": _saved(10), "right": _saved(7)})
        await h.cycle(4)
        assert (h.boxes["left"].amps, h.boxes["right"].amps) == (10, 7)
        h.c.config["ev_chargers"][0]["charge_mode"] = "off"
        await h.cycle(2)
        assert h.boxes["left"].watts == 0
        assert h.boxes["right"].watts == 7 * 690.0


class TestTheCurrentThatIsKept:
    async def test_the_box_fell_back_while_sem_was_away(self, freezer):
        """SEM's last current was 16 A, the box draws 8 A: never back up."""
        h = House(freezer, DAY, [_charger()], amps={"keba": 8},
                  saved={"keba": _saved(16)})
        await h.cycle(4)
        assert set(h.currents()) == {8}

    @pytest.mark.parametrize("dark", ["power", "all"])
    async def test_a_charger_that_does_not_read_yet(self, freezer, dark):
        """Only its power is dark: SEM's own session goes on at its last
        current, so the keep-alive is sent. Nothing of it reads (its
        integration still loads): nothing is sent, and the wait stays."""
        h = _start(freezer, at=NIGHT, night=True)
        h.c._energy_plan_actuation = True
        h.boxes["keba"].dark = dark
        await h.cycle(4)
        assert not {"disable", "enable"} & set(h.services())
        assert h.currents() == [] if dark == "all" else set(h.currents()) == {8}
        h.boxes["keba"].dark = False
        await h.cycle(3)
        assert set(h.currents()) == {8}


    @pytest.mark.parametrize("box, saved, kept", [
        (7, 10, 7), (12, 10, 10), (None, 10, 10)])
    async def test_the_box_is_read_first(self, freezer, box, saved, kept):
        """Its own current, never above SEM's last; SEM's last only when the
        box cannot be read."""
        h = House(freezer, DAY, [_two("go", 1)], amps={"go": box or saved},
                  saved={"go": _saved(saved)})
        if box is None:
            h.c._ev_devices["go"].current_entity_id = "number.not_there"
        await h.cycle(3)
        sent = [d["value"] for _, s, d in h.rig.calls if s == "set_value"]
        assert set(sent) == {kept}

    async def test_a_charge_from_the_box_s_own_app(self, freezer):
        h = _start(freezer, active=False)
        await h.cycle(20)
        assert h.rig.calls == []
        assert "SEM did not start it" in h.c._strategy_per_charger["keba"]
        assert not h.c._ev_devices["keba"]._session_active

    async def test_a_peak_emergency_stops_that_one_too(self, freezer, monkeypatch):
        h = _start(freezer, active=False)
        await h.cycle(3)
        from dataclasses import replace
        orig = h.c._build_fleet_cycle_state
        monkeypatch.setattr(h.c, "_build_fleet_cycle_state",
                            lambda *a, **k: replace(orig(*a, **k),
                                                    peak_state="emergency"))
        await h.cycle(4)
        assert "disable" in h.services()


class TestThePlansHoursSurvive:
    def test_round_trip(self):
        refs = {"keba": ThinSunRefs(
            dark=((DAY, 0.30),), strong=((DAY, NIGHT, 4.5),),
            forecast_known=True, dark_unpriced=(NIGHT,))}
        assert refs_from_store(json.loads(json.dumps(refs_to_store(refs)))) == refs

    @pytest.mark.parametrize("bad", [
        None, [], {"keba": {}}, {"keba": {"dark": [["x", 1]]}}, {"keba": 3}])
    def test_nothing_readable_is_unknown(self, bad):
        assert refs_from_store(bad) is None
