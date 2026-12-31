"""#1512 — a counter taken out of the Energy Dashboard while SEM was off.

At setup SEM reads the Energy Dashboard counters first; the first refresh
then loads the saved start reads of each counter. So at a restart the check
for a changed counter set compared the new set with an empty one and kept
every saved start read. A counter that left while SEM was off was still in
them, and the day's row lost what that counter had counted since midnight:
the grid and battery rows stepped back (HA statistics read a reset), and the
solar and car rows, which only move up, stopped taking what the other
counters counted while SEM was down.

The saved start reads name their own counters. Where they are used, a
counter they hold but the set no longer names is taken out, and what it added
to the day stays in the row. The other counters go on from their own start
reads, so their step across the outage still counts (class 178, round 2).
"""
from __future__ import annotations

import ast
import inspect
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock

import pytest
from freezegun import freeze_time
from homeassistant.core import CoreState

from custom_components.solar_energy_management.coordinator import (
    energy_calculator as ec,
)
from custom_components.solar_energy_management.coordinator.types import (
    PowerReadings,
)
from custom_components.solar_energy_management.utils.time_manager import TimeManager

IMPORT = "sensor.p1_import_tariff_1"
IMPORT_2 = "sensor.p1_import_tariff_2"
IMPORT_NEW = "sensor.p1_meter_import_tariff_2"
EXPORT = "sensor.p1_export_total"
SOLAR = "sensor.inverter_total_yield"
SOLAR_2 = "sensor.inverter_2_total_yield"
STEP = 100   # seconds between cycles, under the integrator's 120 s limit


@pytest.fixture(autouse=True)
def _registry(monkeypatch):
    """Every counter is a meter's own: none counts only while HA runs."""
    from homeassistant.helpers import entity_registry as er
    registry = SimpleNamespace(async_get=lambda eid: SimpleNamespace(platform="dsmr"))
    monkeypatch.setattr(er, "async_get", lambda hass: registry)


def _kwh(value):
    return SimpleNamespace(state=str(round(value, 6)),
                           attributes={"unit_of_measurement": "kWh"})


class Home:
    """A house on a two-tariff P1 meter, maybe with two inverters. A restart
    is a real JSON store round trip, and the counters are configured before
    the store loads, as at setup."""

    def __init__(self, freezer, start, *, imports, solars=(), late=False,
                 unset=False):
        self.freezer = freezer
        self.counters = {IMPORT: 5000.0, IMPORT_2: 300.0, IMPORT_NEW: 300.0,
                         EXPORT: 800.0, SOLAR: 9000.0, SOLAR_2: 4000.0}
        self.hass = MagicMock()
        self.hass.state = CoreState.running
        self.hass.states.get = self._state
        self.hass.config.config_dir = "/config"
        self.imports = list(imports)
        self.solars = list(solars)
        self.late = late   # the Energy Dashboard read after the store loaded
        self.unset = False  # no counters set at the restart (read later)
        self.dark = set()   # counters HA shows unavailable
        self.now = start
        self.sun = None
        self.calc = self._new()

    def _state(self, entity_id):
        if entity_id == "sun.sun":
            return self.sun
        if entity_id in self.dark:
            return SimpleNamespace(state="unavailable", attributes={})
        if entity_id in self.counters:
            return _kwh(self.counters[entity_id])
        return None

    def _configure(self, calc):
        calc.configure_meter_counters(
            self.hass, {"grid_import": list(self.imports),
                        "grid_export": [EXPORT]}, True)
        if self.solars:
            calc.configure_solar_counters(self.hass, list(self.solars), True)

    def _new(self, state=None):
        calc = ec.EnergyCalculator({"update_interval": 10}, TimeManager(self.hass))
        if not (self.late or self.unset):
            self._configure(calc)
        if state is not None:
            calc.restore_state(state)
        if self.late and not self.unset:
            self._configure(calc)
        return calc

    def daylight(self):
        """Sun up; it sets in the evening and rises next morning, so an
        outage around noon passes no sunrise or sunset."""
        self.sun = SimpleNamespace(state="above_horizon", attributes={
            "next_rising": "2026-12-18T07:40:00+00:00",
            "next_setting": "2026-12-17T16:20:00+00:00"})

    def cycle(self, house_w, pv_w):
        self.freezer.move_to(self.now)
        p = PowerReadings(solar_power=pv_w, grid_power=pv_w - house_w)
        p.calculate_derived()
        p.home_consumption_power = house_w
        return self.calc.calculate_energy(p)

    def run(self, hours, *, house_w=2000.0, pv_w=0.0, counting=None):
        """``counting``: counter → share of the house's import (or of the
        PV) it counts. Default: tariff 1 counts all of the import."""
        counting = counting or {IMPORT: 1.0}
        end = self.now + timedelta(hours=hours)
        self.cycle(house_w, pv_w)
        while self.now < end:
            self.now = min(end, self.now + timedelta(seconds=STEP))
            for entity_id, share in counting.items():
                power = pv_w if entity_id in (SOLAR, SOLAR_2) else house_w - pv_w
                self.counters[entity_id] += share * power * STEP / 3.6e6
            self.cycle(house_w, pv_w)

    def restart(self, hours, steps):
        """SEM is down for ``hours``; each counter in ``steps`` moves."""
        self.calc = self._new(json.loads(json.dumps(self.calc.get_state())))
        self.now += timedelta(hours=hours)
        for entity_id, kwh in steps.items():
            self.counters[entity_id] += kwh

    def back(self, house_w=2000.0, pv_w=0.0):
        """The first two cycles after the restart: the first only marks the
        time (the integrator's gap guard), the second reads the counters."""
        self.cycle(house_w, pv_w)
        self.now += timedelta(seconds=10)
        self.cycle(house_w, pv_w)

    def row(self, category):
        today = self.now.date()
        return self.calc._daily_accumulators.get(f"{category}_{today}", 0.0)

    def month(self, category):
        return self.calc._monthly_accumulators.get(
            f"{category}_{self.now.year}_{self.now.month}", 0.0)

    def lifetime(self, category):
        return self.calc._lifetime_accumulators.get(f"lifetime_{category}", 0.0)


T0 = datetime(2026, 12, 17, 0, 0, tzinfo=timezone.utc)
WAIT_H = 5 * STEP / 3600       # five whole cycles
WAIT_KWH = 6.0 * WAIT_H        # at 6 kW
NOON = datetime(2026, 12, 17, 10, 0, tzinfo=timezone.utc)


def _two_tariff_morning(home):
    """2 h on tariff 2, then 2 h on tariff 1: 4 kWh each."""
    home.run(2, counting={IMPORT_2: 1.0})
    home.run(2, counting={IMPORT: 1.0})
    assert home.row("grid_import") == pytest.approx(8.0, abs=0.05)


# --------------------------------------------------------------------------
# Grid and battery rows: they follow the meter both ways
# --------------------------------------------------------------------------

@pytest.mark.unit
class TestTheMeterRows:
    def test_the_reported_case_the_row_keeps_the_removed_counters_kwh(self, freezer):
        home = Home(freezer, T0, imports=[IMPORT, IMPORT_2])
        _two_tariff_morning(home)
        before = (home.row("grid_import"), home.month("grid_import"),
                  home.lifetime("grid_import"))
        home.imports = [IMPORT]        # tariff 2 left the dashboard while down
        home.restart(1, {IMPORT: 2.0})
        home.back()
        # 8 kWh before, and tariff 1's 2 kWh while SEM was down: never 6
        assert home.row("grid_import") == pytest.approx(10.0, abs=0.05)
        assert home.month("grid_import") == pytest.approx(before[1] + 2.0, abs=0.05)
        assert home.lifetime("grid_import") == pytest.approx(before[2] + 2.0, abs=0.05)

    def test_the_row_goes_on_with_the_counters_left(self, freezer):
        home = Home(freezer, T0, imports=[IMPORT, IMPORT_2])
        _two_tariff_morning(home)
        home.imports = [IMPORT]
        home.restart(1, {IMPORT: 2.0})
        home.run(1)
        assert home.row("grid_import") == pytest.approx(12.0, abs=0.05)

    def test_a_counter_added_while_off_books_none_of_its_total(self, freezer):
        home = Home(freezer, T0, imports=[IMPORT])
        home.run(4)
        home.imports = [IMPORT, IMPORT_2]
        home.restart(1, {IMPORT: 2.0, IMPORT_2: 1.0})
        home.back()
        # its 300 kWh total is no part of today; the step it made while SEM
        # was down is not known: it counts from its first read
        assert home.row("grid_import") == pytest.approx(10.0, abs=0.05)
        home.run(1, counting={IMPORT_2: 1.0})
        assert home.row("grid_import") == pytest.approx(12.0, abs=0.05)

    def test_a_counter_renamed_while_off(self, freezer):
        """The same register under a new id: the row goes on from where it
        stood, the other counter's step across the outage counted."""
        home = Home(freezer, T0, imports=[IMPORT, IMPORT_2])
        _two_tariff_morning(home)
        home.imports = [IMPORT, IMPORT_NEW]
        home.restart(1, {IMPORT: 2.0})
        home.back()   # the new id counts from its first read
        home.run(1, counting={IMPORT_NEW: 1.0})
        assert home.row("grid_import") == pytest.approx(12.0, abs=0.05)

    def test_the_same_set_keeps_its_start_reads(self, freezer):
        # the twin: nothing changed, the outage's step is booked as before
        home = Home(freezer, T0, imports=[IMPORT, IMPORT_2])
        _two_tariff_morning(home)
        home.restart(1, {IMPORT: 1.5, IMPORT_2: 0.5})
        home.back()
        assert home.row("grid_import") == pytest.approx(10.0, abs=0.05)

    def test_the_dashboard_read_after_the_store_loaded(self, freezer):
        """Read after the store, the set's first read must not drop the
        saved start reads: the outage's step would be lost."""
        home = Home(freezer, T0, imports=[IMPORT, IMPORT_2], late=True)
        _two_tariff_morning(home)
        home.restart(1, {IMPORT: 2.0})
        home.back()
        assert home.row("grid_import") == pytest.approx(10.0, abs=0.05)

    def test_removed_and_read_after_the_store_loaded(self, freezer):
        home = Home(freezer, T0, imports=[IMPORT, IMPORT_2], late=True)
        _two_tariff_morning(home)
        home.imports = [IMPORT]
        home.restart(1, {IMPORT: 2.0})
        home.back()
        assert home.row("grid_import") == pytest.approx(10.0, abs=0.05)

    def test_a_new_counter_read_late_after_the_restart(self, freezer):
        """Tariff 2 renamed while SEM was off, and the new id loads 500 s
        after the restart while the house runs on it at 6 kW: the integrator
        booked those 0.83 kWh, and no counter delta holds them."""
        home = Home(freezer, T0, imports=[IMPORT, IMPORT_2])
        _two_tariff_morning(home)
        home.imports = [IMPORT, IMPORT_NEW]
        home.restart(1, {})
        home.dark = {IMPORT_NEW}
        home.run(WAIT_H, house_w=6000.0, counting={IMPORT_NEW: 1.0})
        booked = home.row("grid_import")
        assert booked == pytest.approx(8.0 + WAIT_KWH, abs=0.05)
        home.dark = set()
        home.back(6000.0)
        assert home.row("grid_import") >= booked - 1e-6   # not 8.0

    def test_a_counter_added_while_off_and_read_late(self, freezer):
        home = Home(freezer, T0, imports=[IMPORT])
        home.run(4)
        home.imports = [IMPORT, IMPORT_2]
        home.restart(1, {})
        home.dark = {IMPORT_2}
        home.run(WAIT_H, house_w=6000.0, counting={IMPORT_2: 1.0})
        booked = home.row("grid_import")
        assert booked == pytest.approx(8.0 + WAIT_KWH, abs=0.05)
        home.dark = set()
        home.back(6000.0)
        assert home.row("grid_import") >= booked - 1e-6   # not 8.0

    def test_the_twin_with_the_same_set_read_late(self, freezer):
        # the counters own the row: what they counted, all of it
        home = Home(freezer, T0, imports=[IMPORT, IMPORT_2])
        _two_tariff_morning(home)
        home.restart(1, {IMPORT: 2.0})
        home.dark = {IMPORT_2}
        home.run(WAIT_H, house_w=6000.0, counting={IMPORT_2: 1.0})
        home.dark = set()
        home.back(6000.0)
        assert home.row("grid_import") == pytest.approx(10.0 + WAIT_KWH, abs=0.05)

    def test_an_outage_step_beside_a_new_counter_still_counts(self, freezer):
        # tariff 1 counted 2 kWh while down: more than the wait booked
        home = Home(freezer, T0, imports=[IMPORT, IMPORT_2])
        _two_tariff_morning(home)
        home.imports = [IMPORT, IMPORT_NEW]
        home.restart(1, {IMPORT: 2.0})
        home.dark = {IMPORT_NEW}
        home.run(WAIT_H, house_w=6000.0, counting={IMPORT_NEW: 1.0})
        home.dark = set()
        home.back(6000.0)
        assert home.row("grid_import") == pytest.approx(10.0, abs=0.05)

    def test_the_set_read_first_well_after_the_restart(self, freezer):
        """No counters at the restart (the dashboard read later, after an
        edit): the house ran on tariff 2, which is gone by then."""
        home = Home(freezer, T0, imports=[IMPORT, IMPORT_2])
        _two_tariff_morning(home)
        home.unset = True
        home.restart(0, {})
        home.run(0.5, counting={IMPORT_2: 1.0})
        booked = home.row("grid_import")
        assert booked == pytest.approx(9.0, abs=0.05)
        home.imports = [IMPORT]
        home._configure(home.calc)
        home.run(1)
        assert home.row("grid_import") == pytest.approx(11.0, abs=0.05)

    def test_a_new_day_starts_from_the_counters_named_now(self, freezer):
        home = Home(freezer, T0, imports=[IMPORT, IMPORT_2])
        _two_tariff_morning(home)
        home.imports = [IMPORT]
        home.restart(24, {IMPORT: 5.0})
        home.run(1)
        assert home.row("grid_import") == pytest.approx(2.0, abs=0.05)

    @pytest.mark.parametrize("change", ["removed", "added", "renamed", "same"])
    def test_the_row_never_steps_back_over_a_restart(self, freezer, change):
        home = Home(freezer, T0, imports=[IMPORT, IMPORT_2])
        _two_tariff_morning(home)
        published = home.row("grid_import")
        home.imports = {"removed": [IMPORT], "added": [IMPORT, IMPORT_2, IMPORT_NEW],
                        "renamed": [IMPORT, IMPORT_NEW],
                        "same": [IMPORT, IMPORT_2]}[change]
        home.restart(1, {})
        home.back()
        assert home.row("grid_import") >= published - 1e-6

    def test_a_damaged_start_read_does_not_fail_the_restore(self, freezer):
        home = Home(freezer, T0, imports=[IMPORT, IMPORT_2])
        _two_tariff_morning(home)
        state = json.loads(json.dumps(home.calc.get_state()))
        state["meter_baselines"]["grid_import"]["base"][IMPORT_2] = "x"
        home.imports = [IMPORT]
        home.calc = home._new(state)
        home.back()
        # its share is not known: the set starts again from the row
        assert home.row("grid_import") == pytest.approx(8.0, abs=0.05)
        assert IMPORT_2 not in home.calc._meter_baselines["grid_import"]["base"]
        home.run(1)
        assert home.row("grid_import") == pytest.approx(10.0, abs=0.05)


# --------------------------------------------------------------------------
# The solar row: it moves up only
# --------------------------------------------------------------------------

@pytest.mark.unit
class TestTheSolarRow:
    def _morning(self, home):
        home.daylight()
        # each inverter makes 2 kW; the house takes all of it
        home.run(2, house_w=4000.0, pv_w=4000.0,
                 counting={SOLAR: 0.5, SOLAR_2: 0.5})
        assert home.row("solar") == pytest.approx(8.0, abs=0.1)

    def test_an_inverter_removed_while_off(self, freezer):
        home = Home(freezer, NOON, imports=[IMPORT], solars=[SOLAR, SOLAR_2])
        self._morning(home)
        home.solars = [SOLAR]
        home.restart(1, {SOLAR: 2.0})
        home.back(2000.0, 2000.0)
        # inverter 1's 2 kWh while SEM was down count: not lost
        assert home.row("solar") == pytest.approx(10.0, abs=0.1)

    def test_the_same_set_counts_the_outage_as_before(self, freezer):
        home = Home(freezer, NOON, imports=[IMPORT], solars=[SOLAR, SOLAR_2])
        self._morning(home)
        home.restart(1, {SOLAR: 2.0, SOLAR_2: 2.0})
        home.back(4000.0, 4000.0)
        assert home.row("solar") == pytest.approx(12.0, abs=0.1)


# --------------------------------------------------------------------------
# The car rows: a charger's counter removed while SEM was off
# --------------------------------------------------------------------------

LINKS = "sensor.wallbox_links_cumulative_added_energy"
RECHTS = "sensor.wallbox_rechts_cumulative_added_energy"
READ_W = 18_000.0   # 0.05 kWh per 10 s cycle, on the meter too


def _ev_hass(values):
    hass = Mock()
    hass.data = {}
    hass.config = Mock()
    hass.config.config_dir = "/config"

    def _get(entity_id):
        if entity_id not in values:
            return None
        return SimpleNamespace(state=str(values[entity_id]),
                               attributes={"unit_of_measurement": "kWh"})

    hass.states.get = _get
    return hass


def _ev_calc(values, counters, state=None):
    hass = _ev_hass(values)
    calc = ec.EnergyCalculator(
        {"update_interval": 10, "ev_target_time": "11:00",
         "ev_chargers": [{"id": "links"}, {"id": "rechts"}],
         "ev_max_current": 32, "ev_phases": 3, "ev_voltage": 230},
        TimeManager(hass),
    )
    owners = {LINKS: "links", RECHTS: "rechts"}
    # as at setup: configured before the store loads
    calc.configure_ev_counters(
        hass, list(counters), True, complete=True,
        owners={e: owners[e] for e in counters})
    if state is not None:
        calc.restore_state(state)
    return calc


def _ev_cycle(calc, links_w=0.0, rechts_w=0.0):
    calc._last_update = None
    readings = PowerReadings(ev_power=links_w + rechts_w)
    readings.ev_power_per_charger = {"links": links_w, "rechts": rechts_w}
    readings.calculate_derived()
    calc.calculate_energy(readings)


def _ev_rows(calc):
    day = calc._ev_reset_day(None)
    return (
        round(calc._daily_accumulators.get(f"{ec.EV_CATEGORY}_{day}", 0.0), 2),
        round(calc._daily_accumulators.get(
            f"{ec.MIDNIGHT_EV_CATEGORY}_2026-10-04", 0.0), 2),
    )


@pytest.mark.unit
class TestTheCarRows:
    def _rechts_charged(self, clock, values):
        calc = _ev_calc(values, (LINKS, RECHTS))
        _ev_cycle(calc)
        for _ in range(60):   # 3 kWh on the right box, read and counted
            clock.tick(timedelta(seconds=10))
            values[RECHTS] += 0.05
            _ev_cycle(calc, 0.0, READ_W)
        assert _ev_rows(calc) == (3.0, 3.0)
        return json.loads(json.dumps(calc.get_state()))

    def test_a_charger_counter_removed_while_off(self):
        values = {LINKS: 1000.0, RECHTS: 2000.0}
        with freeze_time("2026-10-04 03:00:00") as clock:
            saved = self._rechts_charged(clock, values)
            after = _ev_calc(values, (LINKS,), saved)
            clock.tick(timedelta(minutes=30))
            values[LINKS] += 2.0          # the left box charged meanwhile
            _ev_cycle(after)
            # 3 kWh on the right box, 2 on the left while SEM was down
            assert _ev_rows(after) == (5.0, 5.0)

    def test_the_same_set_counts_the_outage_as_before(self):
        values = {LINKS: 1000.0, RECHTS: 2000.0}
        with freeze_time("2026-10-04 03:00:00") as clock:
            saved = self._rechts_charged(clock, values)
            after = _ev_calc(values, (LINKS, RECHTS), saved)
            clock.tick(timedelta(minutes=30))
            values[LINKS] += 2.0
            _ev_cycle(after)
            assert _ev_rows(after) == (5.0, 5.0)


# --------------------------------------------------------------------------
# Guard: every place that starts a day's start reads checks them
# --------------------------------------------------------------------------

def _builds_start_reads(node: ast.AST) -> bool:
    """A dict with both ``base`` and ``last`` keys: a day's start reads."""
    return any(isinstance(n, ast.Dict)
               and {"base", "last"} <= {k.value for k in n.keys
                                        if isinstance(k, ast.Constant)}
               for n in ast.walk(node))


def _calls(node: ast.AST, name: str) -> bool:
    return any(isinstance(n, ast.Call) and isinstance(n.func, ast.Name)
               and n.func.id == name for n in ast.walk(node))


@pytest.mark.unit
def test_every_counter_model_checks_its_start_reads_against_the_set():
    """A delta model (``anchor + Σ (read − base)``) whose start reads can come
    back from the store must drop the counters the set no longer names, or a
    restart brings #1512 back on that row."""
    tree = ast.parse(Path(inspect.getsourcefile(ec)).read_text())
    builders = {fn.name: fn for fn in ast.walk(tree)
                if isinstance(fn, ast.FunctionDef) and _builds_start_reads(fn)}
    assert set(builders) == {"_reconcile_solar_energy", "_ev_counter_target",
                             "_reconcile_metered_energy"}
    for name, fn in builders.items():
        assert _calls(fn, "_drop_gone_counters"), name
