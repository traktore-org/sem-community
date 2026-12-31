"""(#1523) The module-level helpers of coordinator.py on input they cannot read.

Each helper answers "unknown" in its own safe way instead of raising into
the cycle or the plan. Proves that answer per helper: no tariff, not the
Sun + tariff rule, plug unknown, no plan block, no window mean, the
default block length, no session, export price unknown, 0 W, no number,
an "unreadable" plan core, the forecast as read, the configured size.
"""
from __future__ import annotations

from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import Any

from homeassistant.util import dt as dt_util

from custom_components.solar_energy_management.consts import ev_charge_modes
from custom_components.solar_energy_management.coordinator import (
    coordinator as cm,
    ev_availability,
    restart_hold,
)


def _raises(*args: Any, **kwargs: Any) -> Any:
    raise RuntimeError("boom")


# ── tariffs and modes ────────────────────────────────────────────────


def test_a_charger_tariff_that_cannot_be_read_is_the_house_tariff():
    coord = SimpleNamespace(
        _ev_devices={"c1": object()},
        _surplus_controller=SimpleNamespace(
            device_tariffs=SimpleNamespace(plan_tariff=_raises)))
    assert cm._ev_plan_tariff(coord, "c1") is None

    own = object()
    coord._surplus_controller.device_tariffs.plan_tariff = lambda dev: own
    assert cm._ev_plan_tariff(coord, "c1") is own


def test_an_unreadable_mode_is_not_the_sun_tariff_day_rule(monkeypatch):
    # the host's own look fails and it has no hass to ask further
    host = SimpleNamespace(_tariff_optimized_for=_raises, hass=None)
    assert cm._sun_tariff_day_of(host, {"id": "c1"}) is False

    # the stored mode cannot be read either
    host = SimpleNamespace(_tariff_optimized_for=lambda cfg: False,
                           hass=object(), config={})
    monkeypatch.setattr(ev_charge_modes, "effective_charge_mode_for", _raises)
    assert cm._sun_tariff_day_of(host, {"id": "c1"}) is False


def test_an_unreadable_plug_state_ends_no_start_now(monkeypatch):
    monkeypatch.setattr(ev_availability, "charger_state", _raises)
    host = SimpleNamespace(config={})
    assert cm._now_car_gone(host, object(), {"id": "c1"}, "c1") is None


def test_an_export_price_look_that_fails_is_unknown():
    assert cm._export_known_of(SimpleNamespace(_export_price_known=_raises)) is False
    assert cm._export_known_of(
        SimpleNamespace(_export_price_known=lambda: True)) is True


# ── the thin-sun plan block ──────────────────────────────────────────


def _plan(now: datetime, blocks: list[dict[str, Any]]) -> dict[str, Any]:
    return {"computed_at": now.isoformat(), "blocks": blocks}


def test_a_grid_block_lookup_skips_sun_and_battery_blocks():
    now = dt_util.now()
    start, end = now - timedelta(minutes=5), now + timedelta(minutes=25)
    sun = {"id": "ev:c1", "reason": "solar",
           "start": start.isoformat(), "end": end.isoformat()}
    grid = {"id": "ev:c1", "reason": "cheap_grid",
            "start": start.isoformat(), "end": end.isoformat()}

    assert cm._thin_sun_block_state(_plan(now, [sun]), "c1", now, grid=True) == (
        False, False, None)
    assert cm._thin_sun_block_state(_plan(now, [sun, grid]), "c1", now, grid=True) == (
        True, True, end)


def test_a_plan_block_nobody_can_read_holds_no_block():
    now = dt_util.now()
    broken = {"id": "ev:c1", "reason": "sun_plus_grid",
              "start": "yesterday-ish", "end": "later"}
    assert cm._thin_sun_block_state(_plan(now, [broken]), "c1", now) == (
        False, False, None)


# ── thin-sun sessions ────────────────────────────────────────────────


class _NoAttrs:
    """A host that cannot hold a new attribute."""

    __slots__ = ()


def test_a_host_that_cannot_hold_sessions_still_gets_a_store():
    sessions = cm._thin_sun_sessions_of(_NoAttrs())
    assert sessions == {}
    sessions["c1"] = {"kind": "thin"}          # usable for this call


def test_a_window_nobody_can_read_has_no_mean():
    now = dt_util.now()
    assert cm._window_mean([("not a time", 100.0, 1)], now, 180.0) is None
    # a full, readable window still answers
    full = [[now - timedelta(seconds=170), 300.0, 2], [now, 100.0, 1]]
    assert cm._window_mean(full, now, 180.0) == (300.0 + 100.0) / 3


def test_a_bad_minimum_block_setting_falls_back_to_15_minutes():
    host = SimpleNamespace(config={"ev_min_block_minutes": "a while"})
    assert cm._thin_sun_min_block_s(host) == 900.0
    host.config["ev_min_block_minutes"] = 20
    assert cm._thin_sun_min_block_s(host) == 1200.0


def test_spare_sun_of_a_view_that_cannot_be_read_is_unknown_not_zero():
    assert cm._spare_sun_of(object()) is None


def test_the_sweep_drops_a_record_that_is_no_session():
    now = dt_util.now()
    host = SimpleNamespace(_thin_sun_sessions={
        "junk": "not a dict",
        "live": {"until": now + timedelta(minutes=10), "noted": now},
        "over": {"until": now - timedelta(minutes=1), "noted": now},
    })
    assert sorted(cm._sweep_sessions(host, now)) == ["live"]


def test_the_sweep_survives_a_clock_it_cannot_compare():
    aware = dt_util.now()
    host = SimpleNamespace(_thin_sun_sessions={
        "c1": {"until": aware + timedelta(minutes=10), "noted": aware}})
    naive = datetime(2026, 12, 31, 12, 0, 0)

    sessions = cm._sweep_sessions(host, naive)

    assert sorted(sessions) == ["c1"]          # nothing dropped on a guess


def test_no_cheaper_driving_is_empty_when_it_cannot_be_read(monkeypatch):
    now = dt_util.now()
    host = SimpleNamespace(_thin_sun_sessions={
        "c1": {"kind": "no_cheaper", "until": now + timedelta(minutes=10),
               "noted": now}})
    monkeypatch.setattr(restart_hold, "kept_going", lambda host: set())
    assert cm._no_cheaper_driving(host) == {"c1"}

    monkeypatch.setattr(restart_hold, "kept_going", _raises)
    assert cm._no_cheaper_driving(host) == set()


def test_noting_a_decision_nobody_can_read_changes_no_session():
    now = dt_util.now()
    session = {"kind": "thin", "until": now + timedelta(minutes=10), "noted": now}
    host = SimpleNamespace(_thin_sun_sessions={"c1": dict(session)})

    class _Decision:
        @property
        def reason_code(self) -> str:
            raise RuntimeError("boom")

        def __getattr__(self, name: str) -> Any:
            raise RuntimeError("boom")

    assert cm._note_thin_sun(host, "c1", _Decision()) is None
    assert host._thin_sun_sessions["c1"]["kind"] == "thin"


# ── small readers ────────────────────────────────────────────────────


def test_a_yielded_charger_with_no_number_draws_nothing():
    view = SimpleNamespace(power=SimpleNamespace(power_w="n/a"))
    assert cm._yielded_draw_w(view) == 0.0
    view.power.power_w = 4140
    assert cm._yielded_draw_w(view) == 4140.0


def test_f_or_none_keeps_unreadable_apart_from_zero():
    assert cm._f_or_none("n/a") is None
    assert cm._f_or_none(None) is None
    assert cm._f_or_none("0") == 0.0


def test_an_unreadable_plan_has_a_core_that_matches_nothing_else():
    plan = {"blocks": [{"id": "ev:c1", "power_w": "lots"}]}
    core = cm.plan_decision_core(plan)
    assert core == ("<unreadable>", id(plan))
    assert core != cm.plan_decision_core({"blocks": [{"id": "ev:c1", "power_w": "lots"}]})


def test_a_forecast_whose_age_cannot_be_judged_is_used_as_read():
    data = SimpleNamespace(available=True, last_update=dt_util.now())
    owner = SimpleNamespace(
        _forecast_reader=SimpleNamespace(forecast_data=data), config={})
    naive_now = datetime(2026, 12, 31, 12, 0, 0)
    assert cm.available_forecast(owner, naive_now) is data


def test_the_plan_day_reads_the_raw_remaining_without_a_tracker():
    data = SimpleNamespace(available=True, last_update=None,
                           forecast_remaining_today_kwh=7.5)
    owner = SimpleNamespace(
        _forecast_reader=SimpleNamespace(forecast_data=data),
        config={cm.CONF_INTRADAY_FORECAST: True}, _forecast_tracker=None)
    assert cm.plan_day_remaining_kwh(owner) == 7.5

    owner._forecast_tracker = SimpleNamespace(
        corrected_remaining_kwh=lambda raw: raw / 2)
    assert cm.plan_day_remaining_kwh(owner) == 3.75


# ── battery size and reserve ─────────────────────────────────────────


def test_a_fleet_size_that_is_no_number_falls_back_to_the_one_size():
    coord = SimpleNamespace(
        fleet_battery_capacity_kwh=lambda power: "unknown",
        battery_capacity_kwh=15.0)
    assert cm._fleet_capacity_of(coord, None) == 15.0
    coord.fleet_battery_capacity_kwh = lambda power: 22.5
    assert cm._fleet_capacity_of(coord, None) == 22.5


def test_a_saved_size_that_is_no_number_bridges_nothing(monkeypatch):
    coord = SimpleNamespace(config={})
    monkeypatch.setattr(cm, "energy_size_awaited", lambda coordinator: False)
    monkeypatch.setattr(cm, "saved_home_size", lambda config: "big")
    assert cm.night_tracker_size(coord) is None
    monkeypatch.setattr(cm, "saved_home_size", lambda config: "12.5")
    assert cm.night_tracker_size(coord) == 12.5


def test_a_failed_battery_look_is_not_a_battery(monkeypatch):
    monkeypatch.setattr(cm, "presence_of", lambda coordinator: {})
    reader = SimpleNamespace(
        _last_valid_soc=None, _soc_step_candidate=None,
        auto_detect_battery_capacity_kwh=_raises)
    coord = SimpleNamespace(
        _sensor_reader=reader, _detected_battery_capacity_kwh=None,
        _battery_detect_miss_at=None, config={})
    assert cm.battery_unseen(coord) is True


def test_unreadable_battery_controls_mean_the_install_wide_reserve(monkeypatch):
    monkeypatch.setattr(cm, "captured_battery_control_slugs", _raises)
    cfg = {"battery_reserve_socs": [10, 20]}
    assert cm._per_battery_reserves(object(), cfg) == (False, 2)


def test_a_set_reserve_that_cannot_be_read_is_none(monkeypatch):
    monkeypatch.setattr(cm, "_per_battery_reserves", _raises)
    assert cm._set_reserve_for(SimpleNamespace(config={"battery_mode": "auto"})) is None


# ── registry looks ───────────────────────────────────────────────────


async def test_a_failed_registry_look_names_no_device(hass, monkeypatch):
    from homeassistant.helpers import entity_registry as er

    device_of = cm._entity_device_lookup(hass)
    assert device_of("sensor.unknown") is None
    monkeypatch.setattr(er.async_get(hass), "async_get", _raises)
    assert device_of("sensor.anything") is None


async def test_a_control_entity_without_a_device_never_says_not_now(hass, caplog):
    from homeassistant.helpers import entity_registry as er

    reg = er.async_get(hass)
    entry = reg.async_get_or_create("number", "test", "amps-1")
    assert entry.device_id is None
    assert cm._control_device_says_not_now(hass, entry.entity_id) is False


def test_a_failed_device_look_is_no_answer_and_a_debug_line(caplog):
    import logging

    caplog.set_level(logging.DEBUG, logger=cm._LOGGER.name)
    # no registry behind this hass at all
    assert cm._control_device_says_not_now(SimpleNamespace(data={}), "number.x") is False
    assert "#1032 device look for number.x failed" in caplog.text


# ── the plan's COP ───────────────────────────────────────────────────


def test_the_plan_cop_uses_the_reading_now_where_the_forecast_has_no_row(
        monkeypatch):
    from custom_components.solar_energy_management.coordinator import heat_cost

    asked: list[Any] = []
    monkeypatch.setattr(heat_cost, "device_has_cop_shape", lambda dev: True)
    monkeypatch.setattr(heat_cost, "device_cop_at",
                        lambda dev, t: (asked.append(t) or 3.0, "curve"))
    reads: list[int] = []

    def _outdoor() -> float:
        reads.append(1)
        return 4.5

    coord = SimpleNamespace(_temperature_at=lambda ts: None,
                            _outdoor_temperature_or_none=_outdoor)
    cache: list[Any] = []
    cop_at = cm._plan_cop_fn(coord, object(), cache)

    now = dt_util.now()
    assert cop_at(now) == 3.0
    assert cop_at(now + timedelta(hours=1)) == 3.0
    assert asked == [4.5, 4.5]
    assert len(reads) == 1, "the reading now is read once and kept"
