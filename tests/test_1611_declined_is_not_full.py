"""#1611 — the Plan card said "car is already full" for a car that took no
power.

A car that does not draw at an offered current for 3 minutes is recorded as
a declined start (#1011), and the night plan leaves it out. The plan's one
fullness gate answered a bare yes for both causes, so the collector put the
declined car in the ``car_full`` list and the card printed "car is already
full" on a car plugged in for the first time (a go-e whose start never
reached the charger, #1610).

Now one resolver returns the reason: ``car_full`` or ``car_declined``. The
skip itself is unchanged.
"""
from __future__ import annotations

import inspect
import json
import pathlib
import re
from types import SimpleNamespace
from unittest.mock import MagicMock

from custom_components.solar_energy_management.coordinator.coordinator import (
    SEMCoordinator,
    demand_signature_changed,
)
from custom_components.solar_energy_management.coordinator.demand_labels import (
    ev_not_scheduled,
)
from custom_components.solar_energy_management.coordinator.ev_availability import (
    PLAN_CAR_DECLINED,
    PLAN_CAR_FULL,
    plan_car_left_out_why,
)
from custom_components.solar_energy_management.coordinator.ev_taper_detector import (
    EVTaperDetector,
)

from .test_638_shadow_mode import (  # noqa: F401 — fixtures by name
    _fake_load,
    _fake_self,
    _power,
    _scheduler,
    freeze_targets,
)

_ROOT = pathlib.Path(__file__).resolve().parent.parent
T1 = "2027-01-02T07:00:00+00:00"


def _det(*, full=False, declined=False):
    return SimpleNamespace(still_full=full, declined_start=declined)


def _real_det(*, full=False, declined=False) -> EVTaperDetector:
    det = EVTaperDetector({"ev_battery_capacity_kwh": 60.0})
    if declined:
        det.note_declined_start(T1)
    if full:
        det._full_detected = True   # a taper in THIS plug-in (#1470)
    assert det.declined_start is declined
    assert det.still_full is full
    return det


class TestOneResolverNamesTheCause:
    def test_a_declined_start_is_named_declined(self):
        assert plan_car_left_out_why(_det(declined=True)) == PLAN_CAR_DECLINED

    def test_a_full_car_is_named_full(self):
        assert plan_car_left_out_why(_det(full=True)) == PLAN_CAR_FULL

    def test_a_full_car_that_also_declines_is_full(self):
        assert plan_car_left_out_why(_det(full=True, declined=True)) == PLAN_CAR_FULL

    def test_neither_plans_the_car(self):
        assert plan_car_left_out_why(_det()) is None

    def test_a_draw_over_the_handshake_plans_either(self):
        for d in (_det(declined=True), _det(full=True)):
            assert plan_car_left_out_why(d, drawing_w=3900.0) is None


def _collect(det, freeze_targets, *, devices=None, deficit=3.0):
    fake = _fake_self(devices=[_fake_load()] if devices is None else devices)
    fake._ev_taper_detectors = {"ev_charger": det}
    fake._charger_adapters = {}
    power = _power()
    power.ev_power_per_charger = {"ev_charger": 0.0}
    SEMCoordinator._shadow_energy_plan(
        fake, _scheduler(deficit=deficit), energy=MagicMock(), power=power)
    plan = fake._energy_plan_shadow
    rows = [r for r in plan.get("not_scheduled") or []
            if str(r.get("id")).startswith("ev:")]
    ev_demands = [d for d in plan.get("demands") or []
                  if str(d.get("id")).startswith("ev:")]
    return rows, ev_demands, plan


class TestThePlanSaysWhy:
    def test_a_declined_car_is_left_out_as_declined(self, freeze_targets):
        rows, demands, _ = _collect(_real_det(declined=True), freeze_targets)
        assert rows == [{"id": "ev:ev_charger", "why": "car_declined",
                         "label": None}]
        assert demands == [], "a refused start is still no sink tonight"

    def test_a_full_car_is_still_left_out_as_full(self, freeze_targets):
        rows, demands, _ = _collect(_real_det(full=True), freeze_targets)
        assert rows == [{"id": "ev:ev_charger", "why": "car_full",
                         "label": None}]
        assert demands == []

    def test_a_car_that_neither_refused_nor_filled_is_planned(self, freeze_targets):
        rows, demands, _ = _collect(_real_det(), freeze_targets)
        assert rows == []
        assert [d["id"] for d in demands] == ["ev:ev_charger"]

    def test_the_quiet_night_says_declined_too(self, freeze_targets):
        """No load and no battery need: the 'nothing needs the night'
        answer carries the same row, and its log text names the list."""
        rows, _, plan = _collect(_real_det(declined=True), freeze_targets,
                                 devices=[], deficit=0.0)
        assert plan["demands"] == []
        assert rows == [{"id": "ev:ev_charger", "why": "car_declined",
                         "label": None}]
        assert "car_declined=['ev_charger']" in plan["why"]
        assert "car_full=[]" in plan["why"]


def _coord(det):
    c = SEMCoordinator.__new__(SEMCoordinator)
    c.config = {"ev_chargers": [{"id": "ev_charger", "ev_target_time": "06:00",
                                 "charge_mode": "solar_plus_cheap"}]}
    c.hass = SimpleNamespace(states=SimpleNamespace(get=lambda eid: None))
    c._ev_taper_detectors = {"ev_charger": det}
    c._charger_adapters = {}
    c._surplus_controller = SimpleNamespace(get_devices_sorted=lambda: [])
    c._tariff_provider = SimpleNamespace(
        get_tariff_data=lambda: SimpleNamespace(upcoming_prices=[]))
    return c


def _rest():
    return SimpleNamespace(ev_connected=True, ev_connected_per_charger=None,
                           ev_power_per_charger={"ev_charger": 0.0})


def _ev_term(sig):
    terms = [t for t in sig if t and t[0] == "ev"]
    assert terms, "the ev term must be present, or the compare is vacuous"
    return terms


class TestTheReplanCheck:
    def test_the_accessor_names_the_cause(self):
        assert SEMCoordinator._plan_car_left_out(
            _coord(_real_det(declined=True)), "ev_charger", _rest()) == "car_declined"
        assert SEMCoordinator._plan_car_left_out(
            _coord(_real_det(full=True)), "ev_charger", _rest()) == "car_full"
        assert SEMCoordinator._plan_car_left_out(
            _coord(_real_det()), "ev_charger", _rest()) is None

    def test_a_refusal_is_a_new_ask(self):
        """A planned car then takes no power: it leaves the plan, so the
        night is made again without it."""
        det = _real_det()
        c = _coord(det)
        before = c._energy_plan_demand_signature(_rest())
        det.note_declined_start(T1)
        after = c._energy_plan_demand_signature(_rest())
        assert _ev_term(before) != _ev_term(after)
        assert demand_signature_changed(before, after)

    def test_the_word_alone_is_no_new_ask(self):
        """Declined, then the car also reads full without a draw: both
        skip, and "no power flowed" is still true. Making the night again
        for the word alone would move the other devices for nothing — a
        restart that drops the car's level did exactly that in review."""
        det = _real_det(declined=True)
        c = _coord(det)
        before = c._energy_plan_demand_signature(_rest())
        det._full_detected = True
        assert SEMCoordinator._plan_car_left_out(c, "ev_charger", _rest()) == "car_full"
        after = c._energy_plan_demand_signature(_rest())
        assert _ev_term(before) == _ev_term(after)
        assert not demand_signature_changed(before, after)

    def test_the_term_is_a_plain_bool_as_saved_before(self):
        """An update restart compares against a signature saved by the old
        build, whose car term was a bool: the same value, so no re-plan."""
        def term(det):
            (t,) = _ev_term(_coord(det)._energy_plan_demand_signature(_rest()))
            return t
        planned = term(_real_det())
        for det in (_real_det(declined=True), _real_det(full=True)):
            left_out = term(det)
            assert len(planned) == len(left_out), (planned, left_out)
            diff = [i for i, (a, b) in enumerate(zip(planned, left_out, strict=True))
                    if a != b]
            assert len(diff) == 1, (planned, left_out)
            assert planned[diff[0]] is False and left_out[diff[0]] is True


class TestEveryWordHasText:
    def test_every_left_out_word_has_a_card_text_in_all_languages(self):
        """Each list ``ev_not_scheduled`` takes gives one word; each word
        needs its sentence in all 16 languages, or the card shows nothing."""
        lists = list(inspect.signature(ev_not_scheduled).parameters)[1:]
        assert len(lists) >= 4, "the builder's lists moved"
        rows = ev_not_scheduled(None, *[[f"c{i}"] for i in range(len(lists))])
        words = {r["why"] for r in rows}
        assert {"mode", "disconnected", PLAN_CAR_FULL, PLAN_CAR_DECLINED} <= words
        assert len(words) == len(lists), "two lists share one word"
        langs = json.loads((_ROOT / "dashboard" / "translations.json").read_text())
        assert len(langs) == 16
        for w in sorted(words):
            key = f"energy_plan_why_{w}"
            missing = [lg for lg, t in langs.items() if not t.get(key)]
            assert not missing, f"{key} missing in {missing}"
        en = langs["en"]["energy_plan_why_car_declined"]
        # what SEM saw, not a cause: in #1610 the charger, not the car,
        # never got the start
        assert "full" not in en
        assert not re.search(r"\bcar\b", en), en
        for lg, t in langs.items():
            if lg != "en":
                assert t["energy_plan_why_car_declined"] != en, lg
