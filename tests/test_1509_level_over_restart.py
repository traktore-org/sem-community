"""(#1509, #708) The car's level of this plug-in, known again after a restart.

Two reports, one hole. The last level read and the kWh charged since lived
in memory only. After a restart a sleeping car had no level, so its need was
the whole pack and it charged at the dear rate (#1509: 79 kWh asked, 1.6 kWh
owed). And a car whose cloud says its old level again (a retained message, a
restored state) was believed: 36 % read, 12 kWh charged, a restart, 36 %
again — SEM charged those 12 kWh a second time, past the target (#708).

Everything here runs the REAL cycle, saves through the REAL store (its disk
is a dict, as JSON) and restarts into a new coordinator that loads it. The
clock is ``freezegun``'s.
"""
from __future__ import annotations

import json
import time
from types import SimpleNamespace

import freezegun
import pytest

from custom_components.solar_energy_management.coordinator import (
    ev_night_targets,
    level_memory,
)
from custom_components.solar_energy_management.coordinator import (
    storage as storage_mod,
)
from custom_components.solar_energy_management.coordinator.coordinator import (
    SEMCoordinator,
)

from .cycle_rig import CycleRig

START = "2026-12-23 09:00:00+01:00"
A, B = "wb_a", "wb_b"
PACK = 79.0
HOUSE = {
    "solar_production_sensor": "sensor.solar",
    "grid_power_sensor": "sensor.grid",
    "battery_power_sensor": "sensor.batt",
    "battery_soc_sensor": "sensor.soc",
    "battery_capacity_kwh": 15.0, "battery_reserve_soc": 20,
    "daily_ev_target": 0, "update_interval": 60,
}
KWH = {"unit_of_measurement": "kWh", "device_class": "energy"}


def _charger(cid, *, counters="both", mode="solar_only", **extra):
    c = {
        "id": cid, "name": cid, "ev_min_current": 6, "ev_max_current": 16,
        "ev_phases": 3, "ev_voltage": 230, "charge_mode": mode,
        "ev_current_control_entity": f"number.{cid}_current",
        "ev_connected_sensor": f"binary_sensor.{cid}_plug",
        "ev_power_sensor": f"sensor.{cid}_power",
        "ev_charging_power_sensor": f"sensor.{cid}_power",
        "ev_target_type": "soc", "ev_target_soc": 60.0,
        "ev_target_soc_max": 60.0, "ev_battery_capacity_kwh": PACK,
        "vehicle_soc_entity": f"sensor.{cid}_car",
    }
    if counters in ("both", "session"):
        c["ev_session_energy_sensor"] = f"sensor.{cid}_session"
    if counters in ("both", "lifetime"):
        c["ev_total_energy_sensor"] = f"sensor.{cid}_total"
    c.update(extra)
    return c


class _Box:
    """The hardware: it goes on while Home Assistant is down."""

    def __init__(self, cid, level):
        self.cid, self.plug, self.power = cid, "on", 0.0
        self.car = str(level)          # what the car's sensor says
        self.session, self.total = 0.0, 1000.0

    def run(self, seconds):
        kwh = self.power * seconds / 3_600_000.0
        self.session += kwh
        self.total += kwh

    def replug(self):
        """Out and in again: this box starts its session counter anew."""
        self.plug, self.power, self.session = "on", 0.0, 0.0


class _States:
    """As HA: ``last_changed`` moves with the state only — and after a
    restart every state is new."""

    def __init__(self, world):
        self.world, self._seen = world, {}

    def get(self, eid):
        value = self.world.value(eid)
        if value is None:
            return None
        from homeassistant.util import dt as dt_util
        state, attrs = value
        now = dt_util.utcnow()
        seen = self._seen.get(eid)
        if seen is None or seen[0] != state:
            seen = self._seen[eid] = (state, now)
        return SimpleNamespace(
            entity_id=eid, state=state, attributes=dict(attrs),
            last_changed=seen[1], last_updated=now, last_reported=now)

    def async_all(self, *a, **k):
        return []


class _World:
    def __init__(self, clock, monkeypatch, chargers, levels):
        self.clock, self.chargers = clock, chargers
        self.boxes = {c["id"]: _Box(c["id"], lv)
                      for c, lv in zip(chargers, levels, strict=True)}
        self.sun, self.follow = 0, False
        self.dark = set()              # entities that do not answer
        self.disk = disk = {}
        self.writes, self.full = [], False
        world = self

        class _Store:
            def __init__(self, hass, version, key, *a, **k):
                self.key = key

            async def async_load(self):
                raw = disk.get(self.key)
                return json.loads(raw) if raw else None

            async def async_save(self, data):
                if self.key.endswith("_energy"):
                    world.writes.append(time.monotonic())
                    if world.full:
                        raise OSError("disk full")
                disk[self.key] = json.dumps(data, default=str)

            def async_delay_save(self, *a, **k):
                pass

        monkeypatch.setattr(storage_mod, "Store", _Store)
        self.states = _States(self)
        self.rig = None
        self.boot()

    def value(self, eid):
        if eid in self.dark:
            return "unavailable", {}
        house = {"sensor.solar": self.sun, "sensor.batt": 0, "sensor.soc": 50}
        if eid in house:
            return str(house[eid]), {}
        if eid == "sensor.grid":
            return str(self.sun - 500 - sum(b.power for b in self.boxes.values())), {}
        for cid, b in self.boxes.items():
            own = {
                f"binary_sensor.{cid}_plug": (b.plug, {}),
                f"sensor.{cid}_power": (str(b.power), {"unit_of_measurement": "W"}),
                f"number.{cid}_current": (str(b.power / 690), {}),
                f"sensor.{cid}_car": (b.car, {"unit_of_measurement": "%"}),
                f"sensor.{cid}_session": (str(round(b.session, 3)), KWH),
                f"sensor.{cid}_total": (str(round(b.total, 3)), KWH),
            }
            if eid in own:
                return own[eid]
        return None

    def boot(self):
        self.rig = CycleRig(config=json.loads(json.dumps(HOUSE)),
                            chargers=self.chargers)
        self.rig.hass.states = self.states
        self.heard = 0
        self.c = self.rig.coord
        self.c._storage = None
        self.c.config_entry = SimpleNamespace(
            entry_id="e1", options={}, data={}, title="SEM")

    async def tick(self, n=1, seconds=60):
        for _ in range(n):
            self.clock.tick(seconds)
            for b in self.boxes.values():
                b.run(seconds)
            await self.rig.tick()
            if self.follow:
                for domain, service, data in self.rig.calls[self.heard:]:
                    if (domain, service) == ("number", "set_value"):
                        self.boxes[A].power = 690.0 * float(data["value"])
                self.heard = len(self.rig.calls)

    async def stop(self):
        await self.c._storage.async_close()

    def gone(self, minutes):
        """Nobody watches; the boxes go on."""
        self.clock.tick(minutes * 60)
        for b in self.boxes.values():
            b.run(minutes * 60)

    async def restart(self, minutes=2, meanwhile=None):
        await self.stop()
        self.gone(minutes / 2)
        if meanwhile:
            meanwhile()
        self.gone(minutes / 2)
        self.states._seen.clear()      # HA starts: every state is new
        self.boot()

    def crash(self, minutes=2, meanwhile=None):
        """No last save: the new start reads what is on the disk."""
        if meanwhile:
            meanwhile()
        self.gone(minutes)
        self.states._seen.clear()
        self.boot()

    async def reload(self, minutes=0):
        """SEM only: Home Assistant and its states stay."""
        await self.stop()
        self.gone(minutes)
        self.boot()

    def need(self, cid=A):
        """The live need, read as the cycle reads it."""
        cfg = next(c for c in self.c.config["ev_chargers"] if c["id"] == cid)
        return self.c._calculate_remaining_need(
            None, self.c._own_vehicle_soc(cid), cfg, bound="min")

    def night(self):
        return ev_night_targets.build_night_target_map(self.c, None)

    def det(self, cid=A):
        return self.c._ev_taper_detectors[cid]


@pytest.fixture
def world(monkeypatch):
    with freezegun.freeze_time(START) as clock:
        yield lambda *chargers, levels=(58.0,): _World(
            clock, monkeypatch, list(chargers) or [_charger(A)], levels)


def _owed(level, kwh=0.0, target=60.0):
    return pytest.approx(
        max(0.0, (target - level) / 100 * PACK - kwh * 0.92), abs=0.15)


# ── the reported day ────────────────────────────────────────────────

@pytest.mark.parametrize("counters", ["both", "session", "lifetime", "none"])
async def test_a_car_asleep_after_a_restart_keeps_its_need(world, counters):
    w = world(_charger(A, counters=counters))
    await w.tick(3)
    assert w.need() == _owed(58)
    w.boxes[A].car = "unavailable"
    await w.tick(3)
    await w.restart()
    await w.tick()
    assert w.need() == _owed(58), "it was the whole pack: 79 kWh"
    assert w.night()[A] == _owed(58)
    await w.tick(300)
    assert w.need() == _owed(58), "all day, as long as it sleeps"


async def test_the_plug_sensor_may_come_late(world):
    w = world()
    await w.tick(3)
    w.boxes[A].car = "unavailable"
    await w.restart()
    w.dark = {f"binary_sensor.{A}_plug"}
    await w.tick(4)
    assert w.need() == PACK, "nobody can say yet: as before"
    w.dark = set()
    await w.tick()
    assert w.need() == _owed(58)


async def test_a_counter_may_come_late(world):
    w = world()
    await w.tick(3)
    w.boxes[A].car = "unavailable"
    await w.restart()
    w.dark = {f"sensor.{A}_session"}
    await w.tick(3)
    assert w.need() == PACK
    w.dark = set()
    await w.tick()
    assert w.need() == _owed(58)


async def test_a_second_restart_right_after_the_first(world):
    """The level still waits for the plug sensor when the second one comes."""
    w = world()
    await w.tick(3)
    w.boxes[A].car = "unavailable"
    await w.restart()
    w.dark = {f"binary_sensor.{A}_plug"}
    await w.tick(2)
    await w.restart()
    w.dark = set()
    await w.tick()
    assert w.need() == _owed(58)
    await w.restart()
    await w.tick()
    assert w.need() == _owed(58)


# ── charging over the restart ───────────────────────────────────────

@pytest.mark.parametrize("counters,counted", [
    ("both", True), ("session", True), ("lifetime", True), ("none", False)])
async def test_a_slow_sensor_and_a_charge_that_goes_on(world, counters, counted):
    """The cloud answers every 20 minutes; the box charges on while Home
    Assistant is down. The charger's counters know how much."""
    w = world(_charger(A, counters=counters), levels=(40.0,))
    await w.tick(2)
    w.boxes[A].power = 11000.0
    start = w.boxes[A].total
    await w.tick(10)
    w.boxes[A].car = "unavailable"
    await w.restart(minutes=6)
    await w.tick(5)
    charged = w.boxes[A].total - start
    unseen = 0.0 if counted else 11.0 * 6 / 60
    assert w.need() == pytest.approx(
        0.2 * PACK - (charged - unseen) * 0.92,
        abs=0.35 if counted else 0.6)     # one-minute steps lose the ramp
    # the next reading of the 20-minute sensor wins, lower or higher
    for level in (44.0, 47.5):
        w.boxes[A].car, w.boxes[A].power = str(level), 0.0
        await w.tick()
        assert w.need() == _owed(level)


async def _charge_to_the_target(w, restart):
    """From 36 % by the sun; the box follows SEM's own current writes until
    SEM stops it. Returns the kWh charged."""
    w.sun, w.follow = 14000, True
    start = w.boxes[A].total
    for _ in range(300):
        await w.tick()
        if w.boxes[A].total - start >= 12.0:
            break
    assert w.boxes[A].power > 4000, "SEM charges from the sun"
    if restart:
        await w.restart()
    await w.tick(300)
    assert w.boxes[A].power == 0.0, "SEM stopped it"
    return w.boxes[A].total - start


@pytest.mark.parametrize("counters", ["both", "none"])
async def test_the_old_level_again_does_not_charge_twice(world, counters):
    """#708: 36 % read, 12 kWh charged, a restart, 36 % again. SEM stops
    where it stops with no restart; it went 12 kWh further."""
    cfg = _charger(A, counters=counters)
    plain = await _charge_to_the_target(world(cfg, levels=(36.0,)), False)
    assert plain == pytest.approx(0.24 * PACK / 0.92, abs=1.5)
    charged = await _charge_to_the_target(world(cfg, levels=(36.0,)), True)
    # the two minutes away are counted by the charger, or by nobody
    unseen = 0.0 if counters == "both" else 11.0 * 3 / 60
    assert charged == pytest.approx(plain + unseen, abs=0.3)


async def test_the_old_level_said_before_the_plug_sensor_answers(world):
    w = world(levels=(36.0,))
    await w.tick(2)
    w.boxes[A].power = 11000.0
    start = w.boxes[A].total
    await w.tick(60)
    await w.restart()
    w.dark = {f"binary_sensor.{A}_plug"}
    await w.tick(2)
    w.dark = set()
    await w.tick(2)
    assert w.need() == pytest.approx(
        0.24 * PACK - (w.boxes[A].total - start) * 0.92, abs=0.3)


# ── a new reading ───────────────────────────────────────────────────

@pytest.mark.parametrize("level", [31.0, 57.5, 59.0, 80.0])
async def test_a_new_reading_wins_in_its_own_cycle(world, level):
    w = world()
    await w.tick(3)
    await w.restart()
    w.boxes[A].car = str(level)
    seen = []
    real = w.c._calculate_remaining_need
    w.c._calculate_remaining_need = lambda *a, **k: (
        seen.append(real(*a, **k)) or seen[-1])
    await w.tick()
    assert seen and all(n == _owed(level) for n in seen)
    assert w.det().level_remembered is False


async def test_a_new_reading_wins_after_the_level_was_taken_up(world):
    w = world()
    await w.tick(3)
    w.boxes[A].car = "unavailable"
    await w.restart()
    await w.tick(3)
    assert w.det().level_remembered is True
    w.boxes[A].car = "31"
    await w.tick()
    assert w.need() == _owed(31)


# ── another plug-in: as before ──────────────────────────────────────

async def test_unplugged_meanwhile(world):
    w = world()
    await w.tick(3)

    def _leave():
        w.boxes[A].plug, w.boxes[A].car = "off", "unavailable"

    await w.restart(meanwhile=_leave)
    await w.tick(3)
    assert w.need() == PACK
    w.boxes[A].replug()                # back at once, still asleep
    await w.tick(3)
    assert w.need() == PACK


@pytest.mark.parametrize("counters", ["both", "session"])
@pytest.mark.parametrize("car", ["unavailable", "36.0"])
async def test_driven_and_back_the_counter_started_again(world, counters, car):
    """The same number after a drive too: the session is another one, so
    nothing charged before counts."""
    w = world(_charger(A, counters=counters), levels=(36.0,))
    await w.tick(2)
    w.boxes[A].power = 11000.0
    await w.tick(60)

    def _drive():
        w.boxes[A].replug()
        w.boxes[A].car = car

    await w.restart(minutes=10, meanwhile=_drive)
    await w.tick(2)
    assert w.need() == (PACK if car == "unavailable" else _owed(36))


async def test_another_car_charged_more_than_the_first(world):
    """Its session counter passed the old value; the lifetime counter says
    that two sessions ran."""
    w = world(levels=(40.0,))
    await w.tick(2)
    w.boxes[A].power = 11000.0
    await w.tick(6)                     # 1.1 kWh
    w.boxes[A].car = "unavailable"

    def _swap():
        w.boxes[A].replug()
        w.boxes[A].power = 11000.0      # 1.4 kWh until Home Assistant is back

    await w.restart(minutes=15, meanwhile=_swap)
    await w.tick()
    assert w.boxes[A].session > 1.2
    assert w.need() == PACK


@pytest.mark.parametrize("minutes,kept", [(13, True), (18, False), (600, False)])
async def test_a_long_outage(world, minutes, kept):
    w = world()
    await w.tick(3)
    w.boxes[A].car = "unavailable"
    await w.restart(minutes=minutes)
    await w.tick(2)
    assert w.need() == (_owed(58) if kept else PACK)


async def test_a_plug_sensor_that_comes_too_late(world):
    """Nobody watched the plug for 30 minutes, though Home Assistant ran."""
    w = world()
    await w.tick(3)
    w.boxes[A].car = "unavailable"
    await w.restart()
    w.dark = {f"binary_sensor.{A}_plug"}
    await w.tick(30)
    w.dark = set()
    await w.tick(2)
    assert w.need() == PACK


async def test_no_plug_sensor_no_remembered_level(world):
    cfg = _charger(A)
    del cfg["ev_connected_sensor"]
    w = world(cfg)
    await w.tick(3)
    w.boxes[A].car = "unavailable"
    await w.restart()
    await w.tick(2)
    assert w.need() == PACK


async def test_unplugged_after_the_level_was_taken_up(world):
    w = world()
    await w.tick(3)
    w.boxes[A].car = "unavailable"
    await w.restart()
    await w.tick(3)
    w.boxes[A].plug = "off"
    await w.tick(6)
    w.boxes[A].replug()
    await w.tick()
    assert w.need() == PACK


# ── a crash: only what is on the disk ───────────────────────────────

def _saved(w, cid=A):
    return _intel(w)[1]["ev_intelligence"]["chargers"][cid]["plugin_level"]


async def test_an_unplug_seen_before_a_crash(world):
    """No counter helps: nothing was charged. The dead level must not
    come back when the next car is in."""
    w = world(_charger(A, counters="none"))
    await w.tick(6, seconds=10)
    await w.tick(60)
    w.boxes[A].car = "unavailable"
    await w.tick(6)
    assert _saved(w)["level"] == 58.0
    w.boxes[A].plug = "off"
    await w.tick(5, seconds=10)
    assert _saved(w) is None
    w.crash(meanwhile=w.boxes[A].replug)
    await w.tick(3)
    assert w.need() == PACK


async def test_another_car_plugged_in_before_a_crash(world, monkeypatch):
    w = world(_charger(A, counters="none"))
    await w.tick(70)
    monkeypatch.setattr(storage_mod, "ENERGY_SAVE_INTERVAL", 1e9)
    w.boxes[A].plug, w.boxes[A].car = "off", "unavailable"
    await w.tick(4)
    w.boxes[A].replug()
    w.boxes[A].car = "31"
    await w.tick(2)
    assert _saved(w)["level"] == 31.0
    w.boxes[A].car = "unavailable"
    w.crash()
    await w.tick(2)
    assert w.need() == _owed(31)


async def test_a_refused_level_does_not_come_back_with_a_crash(world, monkeypatch):
    w = world()
    await w.tick(3)
    w.boxes[A].car = "unavailable"
    await w.restart()
    w.dark = {f"binary_sensor.{A}_plug"}
    await w.tick(2)                     # still waiting, and saved so
    monkeypatch.setattr(storage_mod, "ENERGY_SAVE_INTERVAL", 1e9)
    w.dark, w.boxes[A].plug = set(), "off"
    await w.tick(3)
    assert w.need() == PACK
    assert _saved(w) is None


async def test_one_write_per_event_and_none_per_cycle(world):
    w = world()
    await w.tick(70)
    assert w.det().level_write_due is False
    del w.writes[:]
    w.boxes[A].plug = "off"
    await w.tick(20, seconds=10)
    assert w.det().level_write_due is False
    # the event, and the regular save of these 200 s
    assert 1 <= len(w.writes) <= 2


async def test_a_flapping_plug_writes_at_most_once_a_minute(world, monkeypatch):
    w = world()
    await w.tick(20)
    # the regular save is not this rule's
    monkeypatch.setattr(storage_mod, "ENERGY_SAVE_INTERVAL", 1e9)
    del w.writes[:]
    for n in range(30):                     # 20 minutes; each state is held
        w.boxes[A].plug = "off" if n % 2 == 0 else "on"
        await w.tick(4, seconds=10)
    assert 10 <= len(w.writes) <= 21
    gaps = [b - a for a, b in zip(w.writes, w.writes[1:], strict=False)]
    assert min(gaps) >= 60


async def test_a_disk_that_refuses_is_asked_every_five_minutes(world, monkeypatch):
    w = world()
    await w.tick(20)
    monkeypatch.setattr(storage_mod, "ENERGY_SAVE_INTERVAL", 1e9)
    del w.writes[:]
    w.full = True
    w.boxes[A].plug, w.boxes[A].car = "off", "unavailable"
    await w.tick(90, seconds=10)
    assert 2 <= len(w.writes) <= 3
    assert w.need() == PACK, "the cycle goes on"
    w.full = False
    await w.tick(31, seconds=10)
    assert _saved(w) is None
    assert w.det().level_write_due is False


# ── a reload ────────────────────────────────────────────────────────

@pytest.mark.parametrize("minutes", [0, 90])
async def test_a_reload_the_plug_never_opened(world, minutes):
    """Home Assistant kept running: the plug sensor's own time proves it."""
    w = world()
    await w.tick(3)
    w.boxes[A].car = "unavailable"
    await w.tick()
    await w.reload(minutes)
    await w.tick()
    assert w.need() == _owed(58)


async def test_a_reload_after_the_plug_opened(world):
    w = world()
    await w.tick(3)
    w.boxes[A].car = "unavailable"
    await w.stop()
    w.boxes[A].plug = "off"
    w.states.get(f"binary_sensor.{A}_plug")
    w.gone(20)
    w.boxes[A].plug = "on"
    w.states.get(f"binary_sensor.{A}_plug")
    w.gone(20)
    w.boot()
    await w.tick()
    assert w.need() == PACK


async def test_another_car_picked_in_the_settings(world):
    w = world()
    await w.tick(3)
    w.boxes[A].car = "unavailable"
    w.chargers[0]["vehicle_soc_entity"] = "sensor.other_car"
    await w.reload()
    await w.tick(2)
    assert w.need() == PACK


# ── two chargers ────────────────────────────────────────────────────

async def test_each_charger_keeps_its_own(world):
    w = world(_charger(A), _charger(B), levels=(58.0, 40.0))
    await w.tick(3)

    def _b_leaves():
        w.boxes[B].replug()
        w.boxes[B].plug = "off"

    for b in w.boxes.values():
        b.car = "unavailable"
    await w.restart(meanwhile=_b_leaves)
    await w.tick(2)
    assert w.need(A) == _owed(58)
    assert w.need(B) == PACK


async def test_the_second_charger_alone(world):
    w = world(_charger(A), _charger(B), levels=(58.0, 40.0))
    await w.tick(3)
    w.boxes[A].plug = "off"
    await w.tick(5)
    for b in w.boxes.values():
        b.car = "unavailable"
    await w.restart()
    await w.tick(2)
    assert w.need(B) == _owed(40)
    assert w.need(A) == PACK


async def test_a_charger_with_no_detector_takes_no_other_cars_level(world):
    w = world(_charger(A), _charger(B), levels=(58.0, 40.0))
    await w.tick(3)
    for b in w.boxes.values():
        b.car = "unavailable"
    await w.tick()
    del w.c._ev_taper_detectors[B]
    assert w.need(B) == PACK
    assert w.need(A) == _owed(58)


# ── what a remembered level may not do ──────────────────────────────

async def test_never_a_reading_never_full(world):
    w = world(levels=(100.0,))
    await w.tick(3)
    assert w.det().still_full is True
    w.boxes[A].car = "unavailable"
    await w.restart()
    data = await w.rig.tick()
    det = w.det()
    assert w.need() == 0.0
    assert det.still_full is False and det.full_detected is False
    assert det.last_full_timestamp is None
    cfg = w.c.config["ev_chargers"][0]
    assert SEMCoordinator._resolve_charger_soc(w.c, A, cfg) is None
    assert data[f"charger_{A}_vehicle_soc"] is None
    assert data.get(f"charger_{A}_vehicle_soc_last") is None


async def test_the_estimate_cannot_reach_the_need(world):
    """#440/#446: the restored estimate may say anything."""
    w = world()
    await w.tick(3)
    w.boxes[A].car = "unavailable"
    await w.restart()
    await w.tick()
    for since_full in (0.0, 5.0, 79.0):
        w.det()._energy_since_full = since_full
        assert w.need() == _owed(58)
        assert w.night()[A] == _owed(58)


# ── the store ───────────────────────────────────────────────────────

def _intel(w):
    key = next(k for k in w.disk if k.endswith("_energy"))
    return key, json.loads(w.disk[key])


async def test_a_store_of_an_older_version(world):
    w = world()
    await w.tick(3)
    w.boxes[A].car = "unavailable"
    await w.stop()
    key, data = _intel(w)
    for state in (data["ev_intelligence"], data["ev_intelligence"]["chargers"][A]):
        assert "plugin_level" in state
        del state["plugin_level"]
    w.disk[key] = json.dumps(data)
    w.boot()
    await w.tick(2)
    assert w.need() == PACK


async def test_back_to_an_older_version_and_forward(world):
    """An older SEM reads its own keys, which are as they were, and writes
    the state without the new one."""
    w = world()
    await w.tick(3)
    await w.stop()
    _key, data = _intel(w)
    state = data["ev_intelligence"]["chargers"][A]
    assert set(state) - {"plugin_level"} == {
        "anchor_kind", "anchor_at", "last_full_charge", "energy_since_full",
        "estimated_soc", "battery_health_samples", "battery_health_pct",
        "soc_anchored", "hw_total_at_full", "plugin_full_detected",
        "plugin_declined_at", "plugin_saved_at"}


@pytest.mark.parametrize("raw", [
    None, "x", {}, {"level": 58}, [1],
    {"level": "nan", "kwh_since": 0, "saved_at": START, "sources": []},
    {"level": 58, "kwh_since": 0, "saved_at": "2026-12-23T09:00:00", "sources": []},
    {"level": 580, "kwh_since": 0, "saved_at": START, "sources": []},
    {"level": 58, "kwh_since": -1, "saved_at": START, "sources": []},
    {"level": 58, "kwh_since": 0, "saved_at": START, "sources": None},
])
def test_a_broken_record_is_none(raw):
    assert level_memory.SavedLevel.from_state(raw) is None


async def test_a_counter_that_jumps_is_not_believed(world):
    w = world(_charger(A, counters="lifetime"))
    await w.tick(3)
    w.boxes[A].car = "unavailable"

    def _jump():
        w.boxes[A].total += 300.0

    await w.restart(meanwhile=_jump)
    await w.tick(2)
    assert w.need() == PACK


async def test_a_clock_that_went_back(world):
    w = world()
    await w.tick(3)
    w.boxes[A].car = "unavailable"
    await w.stop()
    w.clock.move_to("2026-12-23 08:00:00+01:00")
    w.states._seen.clear()
    w.boot()
    await w.tick(2)
    assert w.need() == PACK
