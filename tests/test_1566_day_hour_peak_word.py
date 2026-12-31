"""#1566 — the plan's day hours without sun carry the tariff's peak word.

@ViperRNMC (Marstek Venus E, dynamic hourly price, "keep the battery for the
peak limit" on), 28.12 at 16:21: the Plan card said "House from the grid
16:21 – 17:03 · the battery is empty or held". The battery gave the house
498 W at the same time.

Live, the peak hold lets go in a dear hour (``peak_hold_verdict``: "expensive
hour — the pack may cover the house"). The plan asks the same rule
(``peak_hold_keeps``) for each slot with the slot's ``import_peak``. A night
slot and a sun slot carried it. A day slot with no sun was built without it:
the default False read as "not dear", so the walk kept the pack in every
dark day hour, until the night window opened at 17:03. Tomorrow's
provisional plan built its day slots with no peak word at all.
"""
from __future__ import annotations

import ast
import re
import textwrap
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from custom_components.solar_energy_management.coordinator import coordinator as coord_mod
from custom_components.solar_energy_management.coordinator import day_ledger, energy_planner
from custom_components.solar_energy_management.coordinator.coordinator import (
    SEMCoordinator,
)
from custom_components.solar_energy_management.coordinator.day_ledger import (
    build_day_slots,
)
from custom_components.solar_energy_management.coordinator.energy_planner import (
    LedgerSlot,
    build_night_ledger,
)
from custom_components.solar_energy_management.coordinator.price_view import (
    PriceView,
    answer_for_level,
)
from custom_components.solar_energy_management.coordinator.sink_verdicts import (
    HELD,
    peak_hold_verdict,
)
from custom_components.solar_energy_management.tariff.tariff_provider import PriceLevel

from ._coordinator_source import COORDINATOR_FILES, PKG, coordinator_source
from .test_638_shadow_mode import (  # noqa: F401 — fixtures come along
    _DayCapableTime,
    _fake_self,
    _power,
    _scheduler,
    freeze_targets,
)

TZ = timezone(timedelta(hours=1))
DAY = datetime(2026, 12, 28, tzinfo=TZ)

#: the report's prices (EUR/kWh) from 16:00 on, and the levels the
#: percentile classifier gave them (p75 0.275, p90 0.293)
PRICES = {16: 0.276, 17: 0.292, 18: 0.317, 19: 0.316, 20: 0.293, 21: 0.282,
          22: 0.255, 23: 0.221}


def _level(price):
    if price >= 0.293:
        return "very_expensive"
    if price > 0.275:
        return "expensive"
    if price > 0.203:
        return "normal"
    return "cheap"


class _ReportTariff:
    """The reporter's evening as a provider: hourly price and level."""

    def get_price_at(self, t):
        return PRICES.get(t.hour, 0.18)

    def get_price_level_at(self, t):
        return _level(self.get_price_at(t))

    def get_price_level(self):
        return "expensive"


#: the live peak hold's inputs on the report: a 5 kW limit, the pack at 74 %
#: under a 100 % buffer, little sun tomorrow
_HOLD = dict(target_w=5000.0, pack_soc=74.0, release_soc=100.0,
             sun_refills_pack=False, released=False)


def _at(hour, minute=0, second=0):
    return DAY.replace(hour=hour, minute=minute, second=second)


def _report_ledger(prov):
    """The plan as the stamp builds it: day slots 16:21 → 17:03 (the night
    window opens), then the night slots, walked with the peak hold."""
    peak = PriceView(prov)
    slots = build_day_slots(
        start=_at(16, 21, 18), end=_at(17, 3), day_kwh=0.0,
        sunrise=_at(8, 52), sunset=_at(16, 43),
        home_w_at=lambda t: 862.3 if t.hour == 16 else 240.4,
        price_at=prov.get_price_at, level_cheap_at=lambda t: False,
        level_peak_at=lambda ts: peak.at(ts).peak)
    t = _at(17, 3)
    while t < _at(23):
        end = min(t.replace(minute=0) + timedelta(hours=1), _at(23))
        slots.append(LedgerSlot(start=t, end=end, price=prov.get_price_at(t),
                                home_w=320.0, import_peak=peak.at(t).peak))
        t = end
    return build_night_ledger(
        slots, soc_kwh=3.79, floor_kwh=1.02, max_discharge_w=2500.0,
        peak_limit_w=5000.0, capacity_kwh=5.12, peak_hold=_HOLD)


def _live_holds(level):
    return peak_hold_verdict(level=level, allowance_known=True,
                             **_HOLD).state == HELD


class TestTheReport:

    def test_the_dear_afternoon_hours_are_not_kept(self):
        """16:21 – 17:03 is an expensive hour: live, the pack covers the
        house there, so the plan draws it there too."""
        ledger = _report_ledger(_ReportTariff())
        day = [s for s in ledger if s.day]
        assert [(s.start.strftime("%H:%M"), s.end.strftime("%H:%M"))
                for s in day] == [("16:21", "17:00"), ("17:00", "17:03")]
        assert all(s.import_peak for s in day)
        assert not any(s.pack_kept for s in day)
        assert all(s.home_batt_kwh > 0 for s in day)

    def test_one_price_one_answer_across_the_window_open(self):
        """17:00 – 17:03 and 17:03 – 18:00 cost the same. Before the fix the
        first was kept and the second was not."""
        ledger = _report_ledger(_ReportTariff())
        at17 = [s for s in ledger if s.start.hour == 17]
        assert len(at17) == 2
        assert at17[0].pack_kept == at17[1].pack_kept

    def test_every_slot_is_kept_exactly_where_live_holds(self):
        prov = _ReportTariff()
        for s in _report_ledger(prov):
            level = prov.get_price_level_at(s.start)
            assert s.pack_kept is _live_holds(level), (
                s.start.strftime("%H:%M"), level)


class TestEverySlotKindCarriesTheWord:
    """The oracle: for every level word, a sun slot and a dark slot both
    carry the word live reads (``answer_for_level(level).peak``)."""

    @pytest.mark.parametrize("level", [lv.value for lv in PriceLevel])
    @pytest.mark.parametrize("sun", [True, False])
    def test_the_slot_word_is_the_live_word(self, level, sun):
        prov = SimpleNamespace(get_price_at=lambda t: 0.25,
                               get_price_level_at=lambda t: level)
        peak = PriceView(prov)
        slots = build_day_slots(
            start=_at(11), end=_at(14), day_kwh=30.0 if sun else 0.0,
            sunrise=_at(7), sunset=_at(17), home_w_at=lambda t: 300.0,
            price_at=prov.get_price_at, level_cheap_at=lambda t: False,
            level_peak_at=lambda ts: peak.at(ts).peak)
        assert slots
        assert all((s.cap_override_w is not None) is sun for s in slots)
        want = answer_for_level(level).peak
        assert all(s.import_peak is want for s in slots), level

    def test_no_peak_reader_is_never_dear(self):
        slots = build_day_slots(
            start=_at(11), end=_at(14), day_kwh=0.0, sunrise=_at(7),
            sunset=_at(17), home_w_at=lambda t: 300.0,
            price_at=lambda t: 0.25, level_cheap_at=lambda t: False)
        assert slots and not any(s.import_peak for s in slots)


# ── the real planner ──────────────────────────────────────────────────────

class _EveningTariff:
    """Expensive 17:00 – 21:00, normal at every other hour."""

    def get_price_at(self, t):
        return 0.30 if 17 <= t.hour < 21 else 0.25

    def get_price_level_at(self, t):
        return "expensive" if t is not None and 17 <= t.hour < 21 else "normal"

    def get_price_level(self):
        return "expensive"


def _peak_hold_fake(monkeypatch, hour):
    fake = _fake_self()
    fake.time_manager = _DayCapableTime()          # night 21:00 – 07:00
    fake._forecast_reader = SimpleNamespace(forecast_data=SimpleNamespace(
        available=True, forecast_remaining_today_kwh=0.0,
        forecast_tomorrow_kwh=0.0))
    fake._tariff_provider = _EveningTariff()
    fake.config.update({"battery_peak_hold_enabled": True,
                        "battery_buffer_soc": 100})
    # the live peak hold's own inputs, as the coordinator reads them
    fake._peak_hold_target_w = lambda: 5000.0
    fake._sun_refills_whole_pack = lambda: False
    fake._peak_hold_was_released = lambda: False
    fixed = datetime(2026, 12, 28, hour, 0,
                     tzinfo=coord_mod.dt_util.DEFAULT_TIME_ZONE)
    monkeypatch.setattr(coord_mod.dt_util, "now", lambda *a, **k: fixed)
    return fake


def test_the_real_plan_draws_the_pack_in_dear_day_hours(freeze_targets, monkeypatch):
    """``_shadow_energy_plan`` end to end, stamped at 17:00 before a 21:00
    window: the dark day hours 17 – 21 are expensive, so the pack covers
    the house there (the card's ``batt`` mark). The normal night hours are
    kept by the peak hold."""
    fake = _peak_hold_fake(monkeypatch, 17)
    SEMCoordinator._shadow_energy_plan(
        fake, _scheduler(deficit=0.0), energy=MagicMock(), power=_power(soc=50.0))
    plan = fake._energy_plan_shadow
    assert isinstance(plan, dict) and plan["slots"], "the planner made no plan"

    def _hour(s):
        return datetime.fromisoformat(s["start"]).hour

    dear = [s for s in plan["slots"] if 17 <= _hour(s) < 21]
    night = [s for s in plan["slots"] if not 17 <= _hour(s) < 21]
    assert len(dear) == 4 and night
    assert all(s.get("batt") for s in dear), dear
    assert not any(s.get("batt") for s in night)


def test_tomorrows_provisional_day_slots_carry_the_word(freeze_targets, monkeypatch):
    """Tomorrow's provisional plan walks its day slots with the same peak
    hold, so they carry the same word."""
    fake = _peak_hold_fake(monkeypatch, 10)
    fake._energy_plan_shadow = {"slots": [{"soc_kwh": 5.0}]}
    built = []
    real = day_ledger.build_day_slots

    def _spy(**kw):
        slots = real(**kw)
        built.append(slots)
        return slots

    walked = []
    real_walk = energy_planner.build_night_ledger

    def _walk_spy(slots, **kw):
        walked.append(kw.get("peak_hold"))
        return real_walk(slots, **kw)

    monkeypatch.setattr(day_ledger, "build_day_slots", _spy)
    monkeypatch.setattr(energy_planner, "build_night_ledger", _walk_spy)
    p = SEMCoordinator._compose_tomorrow_preview(fake, power=_power(soc=50.0))
    assert p is not None and p.get("provisional") is not None
    assert walked and walked[-1] is not None, "the preview walks no peak hold"
    slots = built[-1]
    dear = [s for s in slots if 17 <= s.start.hour < 21]
    assert dear and all(s.import_peak for s in dear)
    assert not any(s.import_peak for s in slots if not 17 <= s.start.hour < 21)


# ── the guard: every slot builder in production carries the word ───────
#
# Opt-out, for a builder whose slots no peak hold ever walks:
#
#     build_day_slots(...)   # NO-PEAK-WALK: <why no peak hold reads these>
#
# The marker sits on a line of the call. Typed and visible, like the
# ``# UNPRICED:`` marker of #924.

_SKIP_DIRS = {"tests", "scripts", "node_modules", "dashboard", ".git"}
_NO_PEAK_WALK = re.compile(r"#\s*NO-PEAK-WALK:\s*\S")
_WORDS = (("build_day_slots", "level_peak_at"), ("LedgerSlot", "import_peak"))


def _production_files():
    out = [p for p in sorted(PKG.rglob("*.py"))
           if not set(p.relative_to(PKG).parts) & _SKIP_DIRS]
    assert out, "no production python found — the walker is broken"
    return out


def _calls(tree, name):
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            f = node.func
            fname = f.id if isinstance(f, ast.Name) else getattr(f, "attr", None)
            if fname == name:
                yield node


def _wordless(source):
    """Lines of ``build_day_slots`` calls with no ``level_peak_at`` and of
    ``LedgerSlot`` calls with no ``import_peak``, unless a line of the call
    carries the ``# NO-PEAK-WALK:`` marker."""
    tree = ast.parse(source)
    lines = source.splitlines()
    bad = []
    for name, word in _WORDS:
        for c in _calls(tree, name):
            if word in {k.arg for k in c.keywords}:
                continue
            span = lines[c.lineno - 1:(c.end_lineno or c.lineno)]
            if any(_NO_PEAK_WALK.search(line) for line in span):
                continue
            bad.append(c.lineno)
    return sorted(bad)


class TestTheGuard:

    def test_every_production_builder_carries_the_peak_word(self):
        bad = {str(p.relative_to(PKG)): _wordless(p.read_text(encoding="utf-8"))
               for p in _production_files()}
        assert {k: v for k, v in bad.items() if v} == {}

    def test_the_guard_sees_the_builders(self):
        """Not vacuous: the walk finds the coordinator's builders and the
        day slots, so a rename cannot empty it."""
        src = coordinator_source()
        assert len(list(_calls(ast.parse(src), "build_day_slots"))) >= 2
        assert list(_calls(ast.parse(src), "LedgerSlot"))
        day = (PKG / "coordinator" / "day_ledger.py").read_text(encoding="utf-8")
        assert len(list(_calls(ast.parse(day), "LedgerSlot"))) >= 2
        assert any(p.name == "energy_plan_assembly.py" for p in COORDINATOR_FILES)
        assert any(p.name == "battery_sim.py" for p in _production_files())

    def test_the_guard_catches_the_old_lines(self):
        old = textwrap.dedent("""
            build_day_slots(start=t, end=day_end, level_peak_at=_peak)
            build_day_slots(start=day_start, end=day_end)
            LedgerSlot(start=t, end=end, import_peak=_peak(t))
            LedgerSlot(start=t, end=slot_end, price=price)
            LedgerSlot(start=t, end=slot_end,
                       price=price)   # NO-PEAK-WALK: a test probe
            LedgerSlot(start=t)   # NO-PEAK-WALK:
        """)
        assert _wordless(old) == [3, 5, 8]
