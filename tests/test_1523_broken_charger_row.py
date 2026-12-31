"""(#1523) A broken row in the charger list does not stop the car's counters.

``ev_chargers`` is a list of dicts. A row that is something else (text, a
number, null: a hand-edited or half-written config) made
``_collect_ev_counter_entities`` raise, and ``_ev_counter_scope`` calls it,
so the day's car energy could not be reconciled at all. Its two siblings
already skipped such a row. Found by the tests written for #1523.

The position of a row still decides which charger is the primary: the
top-level counter belongs to row 0 only.
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from custom_components.solar_energy_management.coordinator.coordinator import (
    SEMCoordinator,
)

BROKEN = ("garage", 7, None, ["wallbox"])


def _coordinator(config, ed_ev=None):
    me = SimpleNamespace(
        config=config, _energy_dashboard_config=SimpleNamespace(ev_energy=ed_ev))
    me._collect_ev_counter_entities = (
        lambda: SEMCoordinator._collect_ev_counter_entities(me))
    me._own_ev_counters = lambda: SEMCoordinator._own_ev_counters(me)
    return me


@pytest.mark.parametrize("row", BROKEN, ids=[type(r).__name__ for r in BROKEN])
def test_a_broken_row_is_skipped_and_the_good_one_counts(row):
    me = _coordinator({"ev_chargers": [
        row, {"id": "wall", "ev_total_energy_sensor": "sensor.wall_kwh"}]})
    assert SEMCoordinator._collect_ev_counter_entities(me) == ["sensor.wall_kwh"]
    boxes, guessed = SEMCoordinator._ev_counter_scope(me)
    assert boxes == {"sensor.wall_kwh": ["wall"]} and guessed == []


def test_the_top_level_counter_stays_with_row_zero():
    """A broken row 0 does not hand the primary's counter to row 1."""
    me = _coordinator({
        "ev_total_energy_sensor": "sensor.first_kwh",
        "ev_chargers": ["garage", {"id": "second"}]})
    # no row names a counter, so only the "no charger list yet" fallback applies
    assert SEMCoordinator._collect_ev_counter_entities(me) == ["sensor.first_kwh"]
    assert SEMCoordinator._own_ev_counters(me) == {"second": None}


def test_a_broken_row_zero_does_not_make_row_one_the_primary():
    """Row 1 keeps its place: the top-level counter is row 0's, and row 0 is
    broken, so nobody gets it while another row names a counter."""
    me = _coordinator({
        "ev_total_energy_sensor": "sensor.first_kwh",
        "ev_chargers": ["garage", {"id": "second"},
                        {"id": "third", "ev_total_energy_sensor": "sensor.third_kwh"}]})
    assert SEMCoordinator._collect_ev_counter_entities(me) == ["sensor.third_kwh"]
    assert SEMCoordinator._own_ev_counters(me) == {
        "second": None, "third": "sensor.third_kwh"}


def test_only_broken_rows_fall_back_like_an_empty_list():
    me = _coordinator({"ev_chargers": ["garage", 7]}, ed_ev="sensor.energy_dashboard_ev")
    assert SEMCoordinator._collect_ev_counter_entities(me) == [
        "sensor.energy_dashboard_ev"]
