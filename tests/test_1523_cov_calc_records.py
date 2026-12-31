"""The night's demand records and the day tags survive bad input (#1523).

Proves:
* ``demand_outcome``: a device that cannot be read is not "measured", a
  ratio without a base is unknown, a restart keeps the good records, drops
  the broken ones and keeps only the newest nights.
* ``day_tag_store``: a statistics row without a usable time is skipped, the
  backfill stores nothing when it cannot know today, has no solar sensor or
  is switched off half-way, a failed save does not lose the tag, and
  cancelling the backfill always finishes.
"""
from __future__ import annotations

import asyncio
import logging
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from custom_components.solar_energy_management.coordinator import day_tag_store
from custom_components.solar_energy_management.coordinator.day_tag_store import (
    KEY_SOLAR,
    DayTagger,
    car_day_notes,
)
from custom_components.solar_energy_management.coordinator.demand_outcome import (
    DemandOutcomeRecorder,
    DemandRecord,
    device_draw,
)
from custom_components.solar_energy_management.coordinator.storage import (
    SEMStorage,
)

UTC = timezone.utc


def _at(h, m=0, day=12):
    return datetime(2026, 8, day, h, m, tzinfo=UTC)


# ── demand_outcome ────────────────────────────────────────────────────────

class _BrokenDevice:
    """A load whose power read raises."""

    rated_power = 2000.0

    def __init__(self, active):
        self.is_active = active

    def observed_power_w(self):
        raise RuntimeError("sensor gone")


class TestDeviceDraw:
    def test_a_read_that_raises_falls_back_to_the_rating_unmeasured(self):
        draw = device_draw(_BrokenDevice(active=True))
        assert draw.watts == 2000.0
        assert draw.measured is False

    def test_an_idle_device_that_cannot_be_read_is_zero_and_unmeasured(self):
        draw = device_draw(_BrokenDevice(active=False))
        assert draw.watts == 0.0
        assert draw.measured is False


class TestRatios:
    def test_nothing_promised_gives_no_delivered_ratio(self):
        rec = DemandRecord(demand_id="ev", planned_kwh=0.0, actual_kwh=3.0)
        assert rec.delivered_ratio is None

    def test_nothing_asked_gives_no_ask_accuracy(self):
        rec = DemandRecord(demand_id="ev", asked_kwh=0.0, actual_kwh=3.0)
        assert rec.ask_accuracy is None

    def test_ask_accuracy_is_actual_over_asked(self):
        rec = DemandRecord(demand_id="ev", asked_kwh=10.0, actual_kwh=7.0)
        assert rec.ask_accuracy == pytest.approx(0.7)


class TestRecorder:
    def test_a_demand_without_an_id_gets_no_record(self):
        rec = DemandOutcomeRecorder(max_gap_s=3600)
        rec.open_night("2026-08-12", [
            {"id": "", "kind": "load", "needed_kwh": 1.0},
            {"id": "ev", "kind": "ev", "needed_kwh": 10.0},
        ])
        assert [r.demand_id for r in rec.open_records()] == ["ev"]

    def test_a_sample_for_an_unknown_demand_is_ignored(self):
        rec = DemandOutcomeRecorder(max_gap_s=3600)
        rec.open_night("2026-08-12", [{"id": "ev", "needed_kwh": 10.0}])
        rec.observe(_at(22), "boiler", power_w=2000.0)
        assert [r.demand_id for r in rec.open_records()] == ["ev"]
        assert rec.open_records()[0].samples == 0

    def test_a_sample_older_than_the_last_one_adds_no_energy(self):
        rec = DemandOutcomeRecorder(max_gap_s=3600)
        rec.open_night("2026-08-12", [{"id": "ev", "needed_kwh": 10.0}])
        rec.observe(_at(22, 30), "ev", power_w=4000.0)
        rec.observe(_at(22, 0), "ev", power_w=4000.0)   # clock went back
        record = rec.open_records()[0]
        assert record.actual_kwh == 0.0
        assert record.gap_s == 0.0

    def test_history_can_be_asked_for_one_demand(self):
        rec = DemandOutcomeRecorder(max_gap_s=3600)
        rec.open_night("2026-08-12", [
            {"id": "ev", "needed_kwh": 10.0},
            {"id": "boiler", "needed_kwh": 2.0},
        ])
        rec.close_night()
        assert [r.demand_id for r in rec.history("boiler")] == ["boiler"]
        assert len(rec.history()) == 2


class TestRestore:
    def test_a_state_that_is_no_dict_changes_nothing(self):
        rec = DemandOutcomeRecorder()
        rec.open_night("2026-08-12", [{"id": "ev", "needed_kwh": 10.0}])
        rec.restore_state("garbage")
        assert rec.night == "2026-08-12"
        assert len(rec.open_records()) == 1

    def test_good_records_come_back_and_only_the_newest_are_kept(self):
        source = DemandOutcomeRecorder(max_gap_s=3600)
        for day in (10, 11, 12):
            source.open_night(f"2026-08-{day}",
                              [{"id": "ev", "needed_kwh": 10.0,
                                "planned_kwh": 8.0, "status": "partial"}],
                              predicted_share=0.5)
            source.observe(_at(22, day=day), "ev", power_w=4000.0)
            source.observe(_at(22, 30, day=day), "ev", power_w=4000.0)
            source.observe_totals(_at(22, day=day), solar_w=0.0, export_w=0.0)
            source.close_night()
        state = source.get_state()

        rec = DemandOutcomeRecorder(max_nights=2)
        rec.restore_state(state)

        assert [r.night for r in rec.history()] == ["2026-08-11", "2026-08-12"]
        assert rec.history()[-1].actual_kwh == pytest.approx(2.0)
        assert [s.night for s in rec.night_summaries()] == [
            "2026-08-11", "2026-08-12"]

    def test_broken_entries_are_dropped_and_the_rest_is_kept(self):
        good = DemandRecord(demand_id="ev", night="2026-08-12",
                            asked_kwh=10.0).as_dict()
        state = {
            "night": "2026-08-12",
            "open": [good, "not a record"],
            "cursors": {"ev": {"ts": "not a time"},
                        "boiler": {"ts": "2026-08-12T22:00:00+00:00",
                                   "power_w": 1500.0}},
            "history": [good, 42],
            "summary": "not a summary",
            "totals_cursor": {"ts": "not a time"},
            "summaries": [{"night": "2026-08-11"}, 7],
        }
        rec = DemandOutcomeRecorder()

        rec.restore_state(state)

        assert rec.night == "2026-08-12"
        assert [r.demand_id for r in rec.open_records()] == ["ev"]
        assert [r.demand_id for r in rec.history()] == ["ev"]
        assert [s.night for s in rec.night_summaries()] == ["2026-08-11"]
        # the broken summary and cursor start again, for the same night
        saved = rec.get_state()
        assert saved["summary"]["night"] == "2026-08-12"
        assert saved["totals_cursor"]["ts"] is None
        assert list(saved["cursors"]) == ["boiler"]


# ── day_tag_store: pure helpers ───────────────────────────────────────────

DAY = date(2026, 10, 12)
START = datetime(2026, 10, 12, tzinfo=UTC)
TODAY = date(2026, 10, 14)


class TestRowTime:
    def test_text_that_is_no_time_gives_none(self):
        assert day_tag_store._row_time({"start": "yesterday"}) is None

    def test_a_start_of_another_kind_gives_none(self):
        assert day_tag_store._row_time({"start": ["x"]}) is None
        assert day_tag_store._row_time(None) is None

    def test_a_time_without_a_zone_is_read_as_utc(self):
        got = day_tag_store._row_time({"start": "2026-10-12T05:00:00"})
        assert got == datetime(2026, 10, 12, 5, tzinfo=UTC)


class TestHourly:
    def test_rows_without_a_usable_time_are_skipped(self):
        rows = [
            {"start": "text", "change": 9.0},
            {"start": datetime(2026, 10, 12, 3), "change": 1.5},
            {"start": START.timestamp() + 4 * 3600, "change": 2.5},
        ]
        got = day_tag_store._hourly(rows, "change", START)
        assert got == {3: 1.5, 4: 2.5}


def test_a_charger_with_no_row_on_the_day_makes_no_note():
    """Only the charger that did report is judged."""
    rows = [{"start": (START + timedelta(hours=h)).timestamp(), "change": 1.0}
            for h in (10, 11)]
    notes = car_day_notes(
        {"sensor.box_a": rows, "sensor.box_b": []},
        {"sensor.box_a": True, "sensor.box_b": True},
        START, START + timedelta(days=1))
    assert notes == []


# ── day_tag_store: the tagger ─────────────────────────────────────────────

def _storage(save_error=None):
    st = SEMStorage.__new__(SEMStorage)
    st._daily_data = {}
    st._energy_data = {}

    async def _save():
        if save_error is not None:
            raise save_error
    st.async_save_daily = _save
    st.get_session_history = lambda: []
    return st


def _state(t, v):
    return SimpleNamespace(last_changed=t, state=str(v))


def _solar_day():
    """A bright day: one reading every half hour from 08:00 to 17:00."""
    return [_state(START + timedelta(minutes=30 * i), 3000)
            for i in range(16, 35)]


def _tagger(states=None, *, storage=None, config=None, today=TODAY,
            stats=None, raw_days=0):
    coord = SimpleNamespace(
        config={"day_tags": True} if config is None else config,
        _forecast_tracker=SimpleNamespace(_history=[]),
        _tracker_date=today,
    )
    st = storage or _storage()
    asked = []

    async def _read_states(_hass, eid, _days, **_kw):
        return (states or {}).get(eid.removeprefix("sensor.sem_"), [])

    async def _read_stats(_hass, start, _end, entity_ids, types=None):
        asked.append(start.date())
        return stats(start.date()) if stats else {}

    def _raw(_hass, _wanted):
        if isinstance(raw_days, Exception):
            raise raw_days
        return raw_days

    tg = DayTagger(SimpleNamespace(), coord, storage=st,
                   read_states=_read_states, read_stats=_read_stats,
                   raw_days=_raw)
    tg._entity_id = lambda key: f"sensor.sem_{key}"
    return tg, st, coord, asked


def _stat_rows(day, kwh_by_hour):
    start = datetime(day.year, day.month, day.day, tzinfo=UTC)
    return {"sensor.sem_daily_solar_energy": [
        {"start": (start + timedelta(hours=h)).timestamp(), "change": v}
        for h, v in kwh_by_hour.items()]}


def _bell(day):
    return _stat_rows(day, {h: 5.0 for h in range(8, 17)})


class TestEntityLookup:
    def test_without_a_registry_there_is_no_entity_and_no_read(self):
        """A hass that has no registry: the tagger reads nothing."""
        coord = SimpleNamespace(config={"day_tags": True})
        reads = []

        async def _read_states(_hass, eid, _days, **_kw):
            reads.append(eid)
            return []

        tg = DayTagger(SimpleNamespace(), coord, storage=_storage(),
                       read_states=_read_states)

        assert tg._entity_id(KEY_SOLAR) is None
        got = asyncio.run(tg._day_states(KEY_SOLAR, DAY, START))
        assert got == []
        assert reads == []

    async def test_an_unknown_key_has_no_entity(self, hass):
        tg = DayTagger(hass, SimpleNamespace(config={}), storage=_storage())
        assert tg._entity_id("no_such_sensor") is None


class TestTagDay:
    def test_a_state_without_a_time_is_left_out(self):
        states = {KEY_SOLAR: [SimpleNamespace(state="3000")] + _solar_day()}
        tg, _st, _c, _a = _tagger(states)
        got = asyncio.run(tg._day_states(KEY_SOLAR, DAY, START))
        assert len(got) == len(_solar_day())

    def test_only_the_days_own_car_sessions_count(self):
        tg, st, _c, _a = _tagger()
        st.get_session_history = lambda: [
            {"end": "2026-10-12T18:00:00", "energy_kwh": 7.5},
            {"timestamp": "2026-10-12T20:00:00", "energy_kwh": 2.0},
            {"end": "2026-10-11T18:00:00", "energy_kwh": 30.0},
            None,
        ]
        assert tg._sessions("2026-10-12") == [7.5, 2.0]

    def test_a_save_that_fails_keeps_the_tag_for_the_next_save(self, caplog):
        st = _storage(save_error=OSError("disk full"))
        tg, st, _c, _a = _tagger({KEY_SOLAR: _solar_day()}, storage=st)

        with caplog.at_level(logging.DEBUG, logger=day_tag_store.__name__):
            tags = asyncio.run(tg.async_tag_day(DAY))

        assert tags["date"] == "2026-10-12"
        assert [t["date"] for t in st.get_day_tags()] == ["2026-10-12"]
        assert "saved later" in caplog.text


class TestBackfill:
    def test_without_todays_date_nothing_is_tagged(self):
        tg, st, _c, asked = _tagger(today=None, stats=_bell)
        assert asyncio.run(tg.async_backfill(days=2)) == 0
        assert asked == [] and st.get_day_tags() == []

    def test_without_a_solar_sensor_nothing_is_tagged(self):
        tg, st, _c, asked = _tagger(stats=_bell)
        tg._entity_id = lambda key: None
        assert asyncio.run(tg.async_backfill(days=2)) == 0
        assert asked == [] and st.get_day_tags() == []

    def test_a_day_count_that_is_no_number_means_the_whole_window(self):
        tg, _st, _c, asked = _tagger(stats=lambda _d: {})
        asyncio.run(tg.async_backfill(days="all"))
        assert len(asked) == day_tag_store.BACKFILL_DAYS
        assert asked[-1] == TODAY - timedelta(days=1)

    def test_no_recorder_for_raw_days_still_tags_from_statistics(self):
        tg, st, _c, _a = _tagger(stats=_bell, raw_days=RuntimeError("none"))
        assert asyncio.run(tg.async_backfill(days=2)) == 2
        assert {t["date"] for t in st.get_day_tags()} == {
            "2026-10-12", "2026-10-13"}

    def test_switched_off_while_reading_stores_nothing(self, caplog):
        def _stats(day):
            coord.config = {}          # the user switches it off mid-run
            return _bell(day)
        tg, st, coord, asked = _tagger(stats=_stats)

        with caplog.at_level(logging.INFO, logger=day_tag_store.__name__):
            stored = asyncio.run(tg.async_backfill(days=3))

        assert stored == 0
        assert len(asked) == 1, "it must stop after the read in flight"
        assert st.get_day_tags() == []
        assert "backfill stopped" in caplog.text

    def test_cancelled_while_tagging_keeps_what_is_stored(self):
        st = _storage()
        puts = []
        real_put = st.put_day_tag

        def _put(rec):
            real_put(rec)
            puts.append(rec["date"])
            tg._cancelled = True       # cancel after the first stored day
        st.put_day_tag = _put
        tg, st, _c, _a = _tagger(stats=_bell, storage=st)

        stored = asyncio.run(tg.async_backfill(days=3))

        assert stored == 1
        assert puts == ["2026-10-11"], "oldest first, then stop"

    def test_a_failed_save_after_the_backfill_still_reports_the_days(
        self, caplog,
    ):
        st = _storage(save_error=OSError("disk full"))
        tg, st, _c, _a = _tagger(stats=_bell, storage=st)
        with caplog.at_level(logging.DEBUG, logger=day_tag_store.__name__):
            assert asyncio.run(tg.async_backfill(days=2)) == 2
        assert "backfilled day tags saved later" in caplog.text


class TestNightlyJob:
    async def test_the_nightly_run_tags_yesterday(self, hass):
        tg, st, _c, _a = _tagger({KEY_SOLAR: _solar_day()}, today=date(2026, 10, 13))
        tg.hass = hass
        tagged = []

        async def _tag(day):
            tagged.append(day)
        tg.async_tag_day = _tag

        unsub = tg.schedule()
        try:
            from homeassistant.util import dt as dt_util
            from custom_components.solar_energy_management.tests.ha_plugin import (
                async_fire_time_changed,
            )
            fire_at = dt_util.now().replace(
                hour=0, minute=15, second=0, microsecond=0) + timedelta(days=1)
            async_fire_time_changed(hass, fire_at)
            await hass.async_block_till_done()
        finally:
            unsub()

        assert tagged == [date(2026, 10, 12)]

    async def test_the_nightly_run_without_a_date_tags_nothing(self, hass):
        tg, _st, _c, _a = _tagger(today=None)
        tg.hass = hass
        tagged = []

        async def _tag(day):
            tagged.append(day)
        tg.async_tag_day = _tag

        unsub = tg.schedule()
        try:
            from homeassistant.util import dt as dt_util
            from custom_components.solar_energy_management.tests.ha_plugin import (
                async_fire_time_changed,
            )
            fire_at = dt_util.now().replace(
                hour=0, minute=15, second=0, microsecond=0) + timedelta(days=1)
            async_fire_time_changed(hass, fire_at)
            await hass.async_block_till_done()
        finally:
            unsub()

        assert tagged == []

    async def test_a_tagging_error_is_logged_not_raised(self, hass, caplog):
        tg, _st, _c, _a = _tagger(today=date(2026, 10, 13))
        tg.hass = hass

        async def _tag(day):
            raise RuntimeError("recorder gone")
        tg.async_tag_day = _tag

        unsub = tg.schedule()
        try:
            from homeassistant.util import dt as dt_util
            from custom_components.solar_energy_management.tests.ha_plugin import (
                async_fire_time_changed,
            )
            fire_at = dt_util.now().replace(
                hour=0, minute=15, second=0, microsecond=0) + timedelta(days=1)
            with caplog.at_level(logging.DEBUG, logger=day_tag_store.__name__):
                async_fire_time_changed(hass, fire_at)
                await hass.async_block_till_done()
        finally:
            unsub()

        assert "day tagging failed" in caplog.text


class _Frozen:
    """A coordinator stand-in that refuses new attributes."""

    __slots__ = ()


class TestCancel:
    def test_a_coordinator_that_cannot_be_written_is_no_error(self):
        day_tag_store.cancel_backfill(_Frozen())      # must not raise

    def test_a_cancel_that_raises_is_logged_and_cleared(self, caplog):
        def _boom():
            raise RuntimeError("already gone")
        coord = SimpleNamespace(_day_tag_backfill_cancel=_boom)

        with caplog.at_level(logging.DEBUG, logger=day_tag_store.__name__):
            day_tag_store.cancel_backfill(coord)

        assert coord._day_tag_backfill_cancel is None
        assert "could not cancel the day-tag backfill" in caplog.text

    def test_start_then_cancel_survives_an_unsubscribe_that_raises(
        self, monkeypatch,
    ):
        from custom_components.solar_energy_management.coordinator import (
            recorder_history,
        )

        def _unsub():
            raise ValueError("listener already removed")
        planned = []

        def _run_after_start(hass, factory, *, name):
            planned.append(name)
            return _unsub
        monkeypatch.setattr(
            recorder_history, "run_after_start", _run_after_start)
        coord = SimpleNamespace(config={})

        day_tag_store.start_backfill(SimpleNamespace(), coord, days=3)
        assert planned == ["sem day-tag backfill"]
        assert callable(coord._day_tag_backfill_cancel)

        day_tag_store.cancel_backfill(coord)
        assert coord._day_tag_backfill_cancel is None
