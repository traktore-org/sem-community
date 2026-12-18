"""(#1507) With no forecast source chosen, the source after a restart
depended on which integration had loaded first.

SEM walks an order: Solcast, Forecast.Solar, Open-Meteo, Helios. After a
restart the integrations load in any order. On the test system (18.12)
Open-Meteo's sensors loaded 0.4 s before SEM looked, Forecast.Solar's 0.3 s
after. SEM took Open-Meteo (16.6 kWh for today) and kept it; after the next
restart it took Forecast.Solar (8.6 kWh). The battery plan made after the
first restart counted twice the sun.

SEM already moved up to Solcast when Solcast loaded late (#562). It did not
move up to any other source.

Now:

* a source higher in the order that starts to read takes over, whichever
  source is in use (every pair of the order is tried below);
* while such a source is installed and not read yet, the one in use only
  stands in: the plan waits for it (the #1503 wait), and so does the day's
  forecast record (#778).
"""
from __future__ import annotations

import itertools
import time
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import CoreState
from homeassistant.util import dt as dt_util

from custom_components.solar_energy_management.coordinator.coordinator import (
    FORECAST_PLAN_WAIT_S,
    SEMCoordinator,
    forecast_ready_for_plan,
)
from custom_components.solar_energy_management.coordinator.forecast_reader import (
    FORECAST_SOLAR_PLATFORM,
    FORECAST_SOURCES,
    HELIOS_PLATFORM,
    OPEN_METEO_SOLAR_PLATFORM,
    SOLCAST_PLATFORM,
    _SOURCE_LABELS,
    ForecastReader,
)

REG = "homeassistant.helpers.entity_registry.async_get"

#: Each source's registry entries: (platform, unique_id, entity_id).
SPEC = {
    "solcast": [
        (SOLCAST_PLATFORM, "total_kwh_forecast_today", "sensor.sc_today"),
        (SOLCAST_PLATFORM, "total_kwh_forecast_tomorrow", "sensor.sc_tomorrow"),
    ],
    "forecast_solar": [
        (FORECAST_SOLAR_PLATFORM, "fs1_energy_production_today", "sensor.fs_today"),
        (FORECAST_SOLAR_PLATFORM, "fs1_energy_production_tomorrow", "sensor.fs_tomorrow"),
    ],
    "open_meteo": [
        (OPEN_METEO_SOLAR_PLATFORM, "om1_energy_production_today", "sensor.om_today"),
        (OPEN_METEO_SOLAR_PLATFORM, "om1_energy_production_tomorrow", "sensor.om_tomorrow"),
    ],
    "helios": [
        (HELIOS_PLATFORM, "h1_energy_day_1", "sensor.h_today"),
        (HELIOS_PLATFORM, "h1_energy_day_2", "sensor.h_tomorrow"),
    ],
}
#: Today's figure per source: the test system's two, and two more.
TODAY = {"solcast": 12.0, "forecast_solar": 8.6, "open_meteo": 16.6,
         "helios": 10.0}
ORDER = tuple(FORECAST_SOURCES)


def test_every_source_is_covered():
    """A new source in the order must be added here, so every pair is
    tried."""
    assert set(SPEC) == set(FORECAST_SOURCES)
    assert set(_SOURCE_LABELS) == set(FORECAST_SOURCES)
    assert ORDER == ("solcast", "forecast_solar", "open_meteo", "helios")


class _House:
    """The entity registry (kept across restarts, so it knows every source
    at once) and the states (only of the sources that have loaded).

    Home Assistant is still starting unless ``run()`` is called; then each
    source's config entry has the state given in ``setup``."""

    def __init__(self, installed, disabled=()):
        self.entries = [
            SimpleNamespace(platform=p, unique_id=u, entity_id=e,
                            disabled_by="user" if name in disabled else None)
            for name in installed for (p, u, e) in SPEC[name]]
        self.loaded: set = set()
        self.dark: set = set()
        #: platform → its config entries' states, once HA runs
        self.setup: dict = {}
        self.hass = MagicMock()
        self.hass.states.get = self._state
        self.hass.state = CoreState.starting
        self.hass.config_entries.async_entries = lambda domain: [
            SimpleNamespace(state=st) for st in self.setup.get(domain, ())]

    def run(self, **setup):
        """Home Assistant runs; ``setup`` maps a source to its entry state
        (default: set up)."""
        self.hass.state = CoreState.running
        for name, (platform, _map) in FORECAST_SOURCES.items():
            self.setup[platform] = [setup.get(name, ConfigEntryState.LOADED)]

    def load(self, *names):
        self.loaded.update(names)
        self.dark.difference_update(names)

    def _state(self, entity_id):
        for name in self.loaded:
            for _p, _uid, eid in SPEC[name]:
                if eid != entity_id:
                    continue
                if name in self.dark:
                    return SimpleNamespace(state="unavailable", attributes={})
                value = TODAY[name] if "today" in eid else TODAY[name] + 1
                return SimpleNamespace(state=str(value), attributes={})
        return None

    def registry(self):
        reg = MagicMock()
        reg.entities.values.return_value = self.entries
        reg.async_get.side_effect = lambda eid: next(
            (e for e in self.entries if e.entity_id == eid), None)
        return reg

    def reader(self, preferred=None):
        return ForecastReader(self.hass, preferred_source=preferred)

    def read(self, reader):
        with patch(REG, return_value=self.registry()):
            return reader.read_forecast()

    def ask(self, reader):
        with patch(REG, return_value=self.registry()):
            return reader.higher_source_loading


# ── the source ──────────────────────────────────────────────────────────────

class TestTheSourceFollowsTheOrder:
    def test_the_reported_restart(self):
        """Open-Meteo first, Forecast.Solar 0.3 s later."""
        house = _House(["forecast_solar", "open_meteo"])
        house.load("open_meteo")
        reader = house.reader()
        assert house.read(reader).source == "open_meteo"

        house.load("forecast_solar")
        data = house.read(reader)
        assert reader.source == "forecast_solar"
        assert data.forecast_today_kwh == 8.6

        # and it stays there: no move back and forth
        for _ in range(3):
            data = house.read(reader)
        assert data.source == "forecast_solar"
        assert data.forecast_today_kwh == 8.6

    def test_both_load_orders_end_on_the_same_source(self):
        """The expected result: the same source after every restart."""
        ends = []
        for first, second in (("open_meteo", "forecast_solar"),
                              ("forecast_solar", "open_meteo")):
            house = _House(["forecast_solar", "open_meteo"])
            reader = house.reader()
            house.load(first)
            house.read(reader)
            house.load(second)
            ends.append(house.read(reader).source)
        assert ends == ["forecast_solar", "forecast_solar"]

    @pytest.mark.parametrize(
        "higher,lower", list(itertools.combinations(ORDER, 2)))
    def test_a_higher_source_that_loads_late_takes_over(self, higher, lower):
        house = _House([higher, lower])
        house.load(lower)
        reader = house.reader()
        assert house.read(reader).source == lower
        house.load(higher)
        data = house.read(reader)
        assert data.source == higher
        assert data.forecast_today_kwh == TODAY[higher]

    @pytest.mark.parametrize(
        "higher,lower", list(itertools.combinations(ORDER, 2)))
    def test_a_lower_source_never_takes_over(self, higher, lower):
        house = _House([higher, lower])
        house.load(higher)
        reader = house.reader()
        house.read(reader)
        house.load(lower)
        for _ in range(3):
            data = house.read(reader)
        assert data.source == higher

    def test_the_highest_source_that_reads_wins(self):
        house = _House(list(ORDER))
        house.load("helios")
        reader = house.reader()
        assert house.read(reader).source == "helios"
        house.load("forecast_solar", "open_meteo")
        assert house.read(reader).source == "forecast_solar"
        house.load("solcast")
        assert house.read(reader).source == "solcast"

    def test_a_higher_source_still_unavailable_is_not_taken(self):
        house = _House(["forecast_solar", "open_meteo"])
        house.load("open_meteo", "forecast_solar")
        house.dark.add("forecast_solar")
        reader = house.reader()
        for _ in range(3):
            data = house.read(reader)
        assert data.source == "open_meteo"

    def test_a_source_that_drops_out_and_returns_is_taken_again(self):
        house = _House(["forecast_solar", "open_meteo"])
        house.load("forecast_solar", "open_meteo")
        reader = house.reader()
        assert house.read(reader).source == "forecast_solar"
        house.dark.add("forecast_solar")
        assert house.read(reader).source == "open_meteo"
        house.dark.discard("forecast_solar")
        assert house.read(reader).source == "forecast_solar"

    def test_a_chosen_source_is_kept(self):
        """A choice outranks the order (#819): no move up from it."""
        house = _House(["forecast_solar", "open_meteo"])
        house.load("open_meteo")
        reader = house.reader(preferred="open_meteo")
        house.read(reader)
        house.load("forecast_solar")
        for _ in range(3):
            data = house.read(reader)
        assert data.source == "open_meteo"

    def test_an_inverter_sensor_is_never_taken_for_forecast_solar(self):
        """Review: ``sensor.energy_production_today`` can be an inverter's
        own counter. Loading late, it must not be taken as a higher source;
        nor at the first look."""
        house = _House(["open_meteo"])
        house.entries.append(SimpleNamespace(
            platform="growatt_server", unique_id="inv_today",
            entity_id="sensor.energy_production_today", disabled_by=None))
        house.load("open_meteo")
        reader = house.reader()
        assert house.read(reader).source == "open_meteo"
        get = house.hass.states.get
        house.hass.states.get = lambda eid: (
            SimpleNamespace(state="23.0", attributes={})
            if eid == "sensor.energy_production_today" else get(eid))
        for _ in range(3):
            data = house.read(reader)
        assert data.source == "open_meteo"
        assert data.forecast_today_kwh == 16.6
        fresh = house.reader()
        assert house.read(fresh).source == "open_meteo"

    def test_an_unregistered_fallback_still_counts(self):
        """No owner known: the fallback stands, as before (#562)."""
        house = _House(["open_meteo"])
        house.load("open_meteo")
        reader = house.reader()
        house.read(reader)
        get = house.hass.states.get
        house.hass.states.get = lambda eid: (
            SimpleNamespace(state="8.6", attributes={})
            if eid == "sensor.energy_production_today" else get(eid))
        assert house.read(reader).source == "forecast_solar"

    def test_an_unknown_stored_name_reads_as_auto(self, caplog):
        """A name SEM does not know is never found. It used to re-run
        detection and log "Detected …" every cycle (review)."""
        import logging
        house = _House(["forecast_solar", "open_meteo"])
        house.load("open_meteo")
        reader = house.reader(preferred="meteo")
        with caplog.at_level(logging.INFO):
            house.read(reader)
            for _ in range(3):
                house.read(reader)
        assert caplog.text.count("Detected ") == 1
        assert reader.should_retry_preference is False
        assert reader.honoured is False, "the request is still not met"
        house.load("forecast_solar")
        assert house.read(reader).source == "forecast_solar"

    def test_a_custom_map_never_moves(self):
        house = _House(["solcast"])
        house.load("solcast")
        house.hass.states.get = lambda eid: (
            SimpleNamespace(state="5.0", attributes={})
            if eid in ("sensor.own_today", "sensor.sc_today") else None)
        reader = ForecastReader(
            house.hass, custom_entities={"forecast_today": "sensor.own_today"})
        for _ in range(3):
            data = house.read(reader)
        assert data.source == "custom"


# ── a stand-in ──────────────────────────────────────────────────────────────

class TestAHigherSourceStillLoading:
    def test_installed_and_not_read_yet(self):
        house = _House(["forecast_solar", "open_meteo"])
        house.load("open_meteo")
        reader = house.reader()
        house.read(reader)
        assert house.ask(reader) is True
        house.load("forecast_solar")
        house.read(reader)
        assert house.ask(reader) is False

    def test_installed_and_unavailable(self):
        house = _House(["forecast_solar", "open_meteo"])
        house.load("open_meteo", "forecast_solar")
        house.dark.add("forecast_solar")
        reader = house.reader()
        house.read(reader)
        assert house.ask(reader) is True

    def test_not_installed(self):
        house = _House(["open_meteo"])
        house.load("open_meteo")
        reader = house.reader()
        house.read(reader)
        assert house.ask(reader) is False

    def test_switched_off(self):
        house = _House(["forecast_solar", "open_meteo"],
                       disabled=("forecast_solar",))
        house.load("open_meteo")
        reader = house.reader()
        house.read(reader)
        assert house.ask(reader) is False

    def test_only_today_switched_off(self):
        """Today's sensor decides, not any sensor of the source."""
        house = _House(["forecast_solar", "open_meteo"])
        for entry in house.entries:
            if entry.entity_id == "sensor.fs_today":
                entry.disabled_by = "user"
        house.load("open_meteo")
        reader = house.reader()
        house.read(reader)
        assert house.ask(reader) is False

    def test_only_a_lower_source_loading(self):
        house = _House(["forecast_solar", "open_meteo"])
        house.load("forecast_solar")
        reader = house.reader()
        house.read(reader)
        assert house.ask(reader) is False

    def test_a_chosen_source_has_its_own_answer(self):
        """``honoured`` says it for a choice; this one stays out."""
        house = _House(["forecast_solar", "open_meteo"])
        house.load("open_meteo")
        reader = house.reader(preferred="open_meteo")
        house.read(reader)
        assert house.ask(reader) is False
        assert reader.honoured is True

    def test_nothing_read_yet(self):
        house = _House(["forecast_solar"])
        reader = house.reader()
        house.read(reader)
        assert house.ask(reader) is False

    @pytest.mark.parametrize("setup,waits", [
        (ConfigEntryState.SETUP_IN_PROGRESS, True),
        (ConfigEntryState.SETUP_RETRY, True),
        (ConfigEntryState.LOADED, False),
        (ConfigEntryState.SETUP_ERROR, False),
        (ConfigEntryState.NOT_LOADED, False),
    ])
    def test_once_home_assistant_runs_only_a_setup_still_going_waits(
            self, setup, waits):
        """A source set up that reads nothing is broken, not loading: it
        must not cost every restart the plan's whole wait (review)."""
        house = _House(["forecast_solar", "open_meteo"])
        house.load("open_meteo")
        reader = house.reader()
        house.read(reader)
        house.run(forecast_solar=setup)
        assert house.ask(reader) is waits

    def test_once_home_assistant_runs_no_entry_does_not_wait(self):
        house = _House(["forecast_solar", "open_meteo"])
        house.load("open_meteo")
        reader = house.reader()
        house.read(reader)
        house.run()
        house.setup.clear()
        assert house.ask(reader) is False

    def test_a_failed_entry_look_does_not_wait(self):
        house = _House(["forecast_solar", "open_meteo"])
        house.load("open_meteo")
        reader = house.reader()
        house.read(reader)
        house.run()

        def boom(domain):
            raise RuntimeError("no config entries")
        house.hass.config_entries.async_entries = boom
        assert house.ask(reader) is False

    def test_no_registry(self):
        house = _House(["forecast_solar", "open_meteo"])
        house.load("open_meteo")
        reader = house.reader()
        house.read(reader)
        with patch(REG, side_effect=RuntimeError("no registry")):
            reader._registry_cache.clear()
            assert reader.higher_source_loading is False


# ── the plan waits ──────────────────────────────────────────────────────────

def _coord(house, reader, uptime_s=5.0):
    with patch.object(SEMCoordinator, "__init__", return_value=None):
        coord = SEMCoordinator.__new__(SEMCoordinator)
    coord.config = {}
    coord._forecast_reader = reader
    coord._boot_monotonic = time.monotonic() - uptime_s
    coord._storage = None
    coord._forecast_ledger = None
    coord._source_ledgers = None
    coord.hass = house.hass
    return coord


class TestThePlanWaits:
    def _restart(self, uptime_s=5.0):
        house = _House(["forecast_solar", "open_meteo"])
        house.load("open_meteo")
        reader = house.reader()
        house.read(reader)
        return house, reader, _coord(house, reader, uptime_s)

    def _ready(self, house, coord):
        with patch(REG, return_value=house.registry()):
            return forecast_ready_for_plan(coord)

    def test_no_plan_on_the_stand_in(self):
        house, _reader, coord = self._restart()
        assert self._ready(house, coord) is False

    def test_the_plan_is_made_once_the_higher_source_reads(self):
        house, reader, coord = self._restart()
        house.load("forecast_solar")
        house.read(reader)
        assert reader.source == "forecast_solar"
        assert self._ready(house, coord) is True

    def test_a_broken_higher_source_does_not_hold_the_plan(self):
        """Home Assistant runs, Forecast.Solar is set up and reads nothing:
        plan on Open-Meteo at once."""
        house, reader, coord = self._restart()
        house.run()
        assert reader.source == "open_meteo"
        assert self._ready(house, coord) is True

    def test_a_higher_source_that_never_reads_does_not_hold_the_plan(self):
        house, _reader, coord = self._restart(FORECAST_PLAN_WAIT_S + 1)
        assert self._ready(house, coord) is True

    def test_a_house_with_one_source_does_not_wait(self):
        house = _House(["open_meteo"])
        house.load("open_meteo")
        reader = house.reader()
        house.read(reader)
        assert self._ready(house, _coord(house, reader)) is True


# ── the day's forecast record ───────────────────────────────────────────────

class TestTheDayRecordWaits:
    NOW = datetime(2026, 12, 18, 6, 18, tzinfo=dt_util.get_default_time_zone())

    def _cycle(self, house, coord, reader, at, data=None):
        """One cycle at ``at``: the read, then the record."""
        with patch(REG, return_value=house.registry()), \
                patch("homeassistant.util.dt.now", return_value=at):
            if data is None:
                data = reader.read_forecast()
            try:
                coord._record_forecast_horizons(
                    data, SimpleNamespace(daily_solar=0.0), at,
                    SimpleNamespace(solar_downtime_min_today=0.0))
            except (AttributeError, TypeError):
                # The publish tail needs a full coordinator. The source
                # ledgers (#822) run after the record block: a failure
                # before them would leave this unset.
                assert coord._source_ledgers is not None, (
                    "the method failed before the record ran")

    def test_the_stand_in_is_not_recorded(self):
        house = _House(["forecast_solar", "open_meteo"])
        house.load("open_meteo")
        reader = house.reader()
        coord = _coord(house, reader)
        day = str(self.NOW.date())

        self._cycle(house, coord, reader, self.NOW)
        assert reader.source == "open_meteo"
        assert coord._forecast_ledger.forecast_for(day, 0) is None

        house.load("forecast_solar")
        self._cycle(house, coord, reader, self.NOW + timedelta(seconds=10))
        assert coord._forecast_ledger.forecast_for(day, 0) == 8.6
        assert coord._forecast_ledger.forecast_for(
            str(self.NOW.date() + timedelta(days=1)), 1) == 9.6

    def test_past_the_wait_the_stand_in_is_recorded(self):
        house = _House(["forecast_solar", "open_meteo"])
        house.load("open_meteo")
        reader = house.reader()
        coord = _coord(house, reader, uptime_s=FORECAST_PLAN_WAIT_S + 1)
        self._cycle(house, coord, reader, self.NOW)
        assert coord._forecast_ledger.forecast_for(
            str(self.NOW.date()), 0) == 16.6

    def test_an_empty_read_still_reaches_the_warning(self):
        """#1502's wait starts on the first empty read: the record's wait
        must not hold it back."""
        house = _House(["forecast_solar"])
        reader = house.reader()
        coord = _coord(house, reader)
        with patch.object(SEMCoordinator, "_warn_empty_forecast") as warn:
            self._cycle(house, coord, reader, self.NOW, data=SimpleNamespace(
                forecast_today_kwh=0.0, forecast_tomorrow_kwh=0.0,
                forecast_d2_kwh=0.0))
        warn.assert_called_once()

    def test_a_waiting_record_does_not_warn(self):
        """A stand-in that reads is no empty forecast."""
        house = _House(["forecast_solar", "open_meteo"])
        house.load("open_meteo")
        reader = house.reader()
        coord = _coord(house, reader)
        with patch.object(SEMCoordinator, "_warn_empty_forecast") as warn:
            self._cycle(house, coord, reader, self.NOW)
        warn.assert_not_called()
