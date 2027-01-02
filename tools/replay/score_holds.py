"""(#1614) The score with SEM's price holds.

The hour model (``battery_sim``) gives SEM no sink verdicts, so it runs
without its price holds: keep the battery in cheap hours, keep it for the
dear hour, keep it for the peak limit, save it for the dearest hours.
``HoldMaker`` makes the verdicts for each simulated hour of one stretch,
the way the coordinator makes them each cycle, and the hour model hands
them to ``decide_battery`` (``battery_sim.VerdictsAt``).

What is real: the tariff provider, the coordinator's own helper methods
(run on a coordinator that is never started, ``_Home``), the trackers of
the two dear-hour holds, and ``sink_verdicts`` itself. ``INPUTS`` names
how each input is filled; ``NOT_MODELLED`` names the ones that are not,
and why. A test reads the coordinator's call and fails when it passes an
input that is in neither.

What is not real:

* the forecast is perfect: the sun and the house use still to come are
  the recorded hours of the stretch itself. Past the end of the stretch
  the last day stands in for the next;
* sunrise and sunset are the first and the last hour with sun in the
  recorded day;
* the clock moves in hours, and the provider's clock is set to each hour
  (``clock``);
* hourly prices: tomorrow's are known from ``TOMORROW_PRICES_FROM_H``.

The prices are the ones the bills are counted with. The provider is the
first real one that gives exactly those prices (``tariff_for``); an hour
where it gives another price stops the run.
"""
from __future__ import annotations

import logging
from contextlib import contextmanager
from datetime import date as _date, datetime, timedelta, timezone
from types import SimpleNamespace
from typing import (Any, Callable, Dict, Iterator, List, Mapping, Optional,
                    Sequence, Tuple)
from unittest import mock

from homeassistant.util import dt as dt_util

from ...analytics.simulation.battery_sim import (
    DEFAULT_SUNRISE,
    SUNRISE_KWH,
    DayResult,
    SimHour,
    SimParams,
    SimState,
    _allowed_w,
    sim_config,
)
from ...analytics.simulation.hourly_day import HOURS, HourlyDay
from ...consts.core import (
    DEFAULT_EMERGENCY_PEAK_LEVEL,
    DEFAULT_LOAD_MANAGEMENT_ENABLED,
    DEFAULT_PEAK_HYSTERESIS,
    DEFAULT_PEAK_LIMIT_UNLIMITED,
    DEFAULT_WARNING_PEAK_LEVEL,
)
from ...coordinator import coordinator as _coordinator
from ...coordinator import reason_codes as RC
from ...coordinator.coordinator import (
    SEMCoordinator,
    _dear_hold_of,
    _keep_full_now,
    _save_inputs,
)
from ...coordinator.day_ledger import tariff_price_at
from ...coordinator.forecast_reader import ForecastData
from ...coordinator.price_signal import absence_word
from ...coordinator.price_view import PriceView
from ...coordinator.sink_verdicts import HELD, sink_verdicts
from ...features.load_management import LoadManagementCoordinator
from ...tariff.calendar_provider import CalendarTariffProvider
from ...tariff.tariff_provider import (
    DynamicTariffProvider,
    StaticTariffProvider,
)

#: hourly prices: the hour of the day from which tomorrow's are known (a
#: day-ahead market gives them around 13:00)
TOMORROW_PRICES_FROM_H = 13

#: a day with no sun: its sun frame
_NO_SUN_SET = 18

#: the price the provider gives and the price the bill counts may differ
#: by this much (float noise)
_PRICE_EPS = 1e-6

#: the provider must give the stretch's prices, and the week after it
_CHECK_DAYS_AFTER = 7

#: the entity the hourly prices are read from
_PRICE_ENTITY = "sensor.score_price"

#: How each input of ``sink_verdicts`` is filled here. "real": the same
#: code the coordinator runs. "shape": from the prices of the bills.
#: "forecast": the recorded hours stand in for the forecast.
INPUTS: Dict[str, str] = {
    "now": "the simulated hour (the clock the provider reads)",
    "tariff_level": "real: PriceView(provider).compared_level(), else "
                    "price_signal.absence_word, on the provider of the "
                    "shape's prices",
    "upcoming": "real: provider.get_tariff_data().upcoming_prices (read "
                "only with the export guard on)",
    "export_rate": "shape: the hour's export price, through the provider "
                   "(read only with the export guard on)",
    "export_rate_known": "True: the shape has an export price every hour",
    "house_sink_enabled": "the settings: battery_house_sink_enabled",
    "morning_hours": "the settings: ev_morning_window_hours (read only "
                     "with the morning window on)",
    "forecast_refills_pack": "real: SEMCoordinator._forecast_refills_pack; "
                             "forecast (read only with the morning window "
                             "on)",
    "peak_hold_enabled": "real: SEMCoordinator._peak_hold_inputs; the "
                         "settings: battery_peak_hold_enabled",
    "peak_hold_target_w": "real: SEMCoordinator._peak_hold_target_w, on "
                          "the load manager's limit as the settings give it",
    "peak_allowance_known": "the hour model's own allowance "
                            "(battery_sim._allowed_w), the one its view "
                            "carries",
    "pack_soc": "the simulated pack's level at the start of the hour",
    "peak_hold_release_soc": "the settings: battery_buffer_soc",
    "sun_refills_pack": "real: SEMCoordinator._sun_refills_whole_pack; "
                        "forecast",
    "peak_hold_released": "real: SEMCoordinator._peak_hold_was_released and "
                          "_note_peak_hold, carried from hour to hour",
    "keep_full": "real: coordinator._keep_full_now; the settings: "
                 "battery_keep_full_to_cheap_end; forecast",
    "rate_cheap": "real: coordinator._dear_hold_of (DearHoldTracker) on "
                  "the provider",
    "sun_fits": "real: coordinator._dear_hold_of; forecast",
    "dear_from": "real: coordinator._dear_hold_of, PriceView.dear_rate_from",
    "saved_for_dearer": "real: coordinator._save_inputs "
                        "(SaveForDearTracker); forecast",
    "dearer_from": "real: coordinator._save_inputs",
}

#: The inputs that are not modelled, and why.
NOT_MODELLED: Dict[str, str] = {
    "export_guard_enabled": "off: the hour model has no export guard (its "
                            "view says off), so a closed meter would change "
                            "nothing in the bill",
    "export_threshold": "read only with the export guard on",
    "export_at": "read only with the export guard on",
    "morning_window_enabled": "off: the pack never feeds the car in the "
                              "score",
    "departure": "read only with the morning window on; it comes from an "
                 "entity the recorded hours do not hold",
}

#: the house holds, by the word the report uses
HOLD_KINDS = ("cheap_hour", "keep_full", "dear_hour", "peak_limit",
              "dearest_hours")
_KIND_OF_CODE = {
    RC.BATTERY_KEEP_FULL: "keep_full",
    RC.BATTERY_KEPT_FOR_DEAR: "dear_hour",
    RC.BATTERY_PEAK_HOLD: "peak_limit",
    RC.BATTERY_SAVED_FOR_DEARER: "dearest_hours",
}


def hold_kind(verdict: Any) -> Optional[str]:
    """Which hold a house verdict is (``HOLD_KINDS``), or ``None`` when
    the house is open."""
    if getattr(verdict, "state", "") != HELD:
        return None
    return _KIND_OF_CODE.get(getattr(verdict, "reason_code", ""), "cheap_hour")


def holds_on(cfg: Mapping[str, Any]) -> List[str]:
    """The hold switches that are on in the settings."""
    names = (("battery_house_sink_enabled", "house sink"),
             ("battery_keep_full_to_cheap_end", "keep full"),
             ("battery_peak_hold_enabled", "peak hold"))
    return [word for key, word in names if bool(cfg.get(key, False))]


def _aware(t: datetime) -> datetime:
    """A simulated hour (local wall clock) as a moment Home Assistant's
    clock can give."""
    return t if t.tzinfo is not None else t.replace(
        tzinfo=dt_util.DEFAULT_TIME_ZONE)


def _wall(t: datetime) -> datetime:
    """The local wall clock of a moment."""
    return t if t.tzinfo is None else dt_util.as_local(t).replace(tzinfo=None)


@contextmanager
def clock(now: datetime) -> Iterator[None]:
    """Home Assistant's clock reads ``now`` inside the block. Every module
    of SEM asks ``dt_util.now()``, the tariff providers too."""
    def _now(time_zone: Any = None) -> datetime:
        return now if time_zone is None else now.astimezone(time_zone)

    def _utcnow() -> datetime:
        return now.astimezone(timezone.utc)

    with mock.patch.object(dt_util, "now", _now), \
            mock.patch.object(dt_util, "utcnow", _utcnow):
        yield


class _Failures(logging.Handler):
    def __init__(self) -> None:
        super().__init__(logging.DEBUG)
        self.seen: List[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        if record.exc_info:
            self.seen.append(record)


@contextmanager
def _loud() -> Iterator[None]:
    """The coordinator logs a hold's failed facts and goes on without the
    hold. Here that is an error: the score would judge SEM without it."""
    log = logging.getLogger(_coordinator.__name__)
    seen, level = _Failures(), log.level
    log.addHandler(seen)
    log.setLevel(logging.DEBUG)
    try:
        yield
    finally:
        log.removeHandler(seen)
        log.setLevel(level)
    if seen.seen:
        rec = seen.seen[0]
        raise RuntimeError(f"a hold's facts failed: {rec.getMessage()}") \
            from (rec.exc_info[1] if rec.exc_info else None)


# ── the prices as a real tariff ───────────────────────────────────────

class _Prices:
    """Hourly prices read from a sensor's ``today`` and ``tomorrow`` lists,
    as a price integration gives them. A new state each hour."""

    def __init__(self, day_prices: Callable[[_date], Sequence[float]]) -> None:
        self._day_prices = day_prices
        self._state: Any = None
        self.states = self

    def set_hour(self, now: datetime) -> None:
        wall = _wall(now)
        today = [float(p) for p in self._day_prices(wall.date())]
        attrs: Dict[str, Any] = {"today": today}
        if wall.hour >= TOMORROW_PRICES_FROM_H:
            attrs["tomorrow"] = [float(p) for p in self._day_prices(
                wall.date() + timedelta(days=1))]
        self._state = SimpleNamespace(
            state=str(today[wall.hour]), attributes=attrs, last_updated=now)

    def get(self, entity_id: str) -> Any:
        return self._state if entity_id == _PRICE_ENTITY else None


def _dear_blocks(prices: Sequence[float], dear: float) -> List[Tuple[int, int]]:
    """The runs of hours at the dear price, as ``(start, end)``."""
    out: List[Tuple[int, int]] = []
    start: Optional[int] = None
    for h in range(HOURS + 1):
        is_dear = h < HOURS and abs(prices[h] - dear) < _PRICE_EPS
        if is_dear and start is None:
            start = h
        elif not is_dear and start is not None:
            out.append((start, h))
            start = None
    return out


def _calendar_rules(blocks_by_weekday: Mapping[int, Sequence[Tuple[int, int]]]
                    ) -> List[Dict[str, Any]]:
    rules: List[Dict[str, Any]] = []
    for weekday, blocks in sorted(blocks_by_weekday.items()):
        for start, end in blocks:
            # a rule is one stretch of a day: a whole day is two rules
            parts = [(0, 12), (12, HOURS)] if (start, end) == (0, HOURS) \
                else [(start, end)]
            for a, b in parts:
                rules.append({"days": [weekday], "tariff": "ht",
                              "start": f"{a:02d}:00",
                              "end": f"{b % HOURS:02d}:00"})
    return rules


def tariff_for(day_prices: Callable[[_date], Sequence[float]], first: _date,
               days: int, export_rate: float, cfg: Mapping[str, Any]
               ) -> Tuple[Any, str, Optional[_Prices]]:
    """``(provider, what it is, its price feed)``: the first real tariff
    provider that gives exactly ``day_prices`` on every hour of the
    stretch and of the week after it. One price: the static provider. Two
    prices: the static provider (two rates, the weekend at the low one),
    else a calendar. Else the dynamic provider, fed hour by hour (the feed
    is ``None`` for the others)."""
    span = [first + timedelta(days=i) for i in range(days + _CHECK_DAYS_AFTER)]
    by_day = {d: [float(p) for p in day_prices(d)] for d in span}
    levels = sorted({round(p, 6) for prices in by_day.values() for p in prices})
    found: List[Tuple[Any, str]] = []
    if len(levels) == 1:
        found.append((StaticTariffProvider(
            peak_rate=levels[0], off_peak_rate=levels[0],
            export_rate=export_rate), "static, one price"))
    elif len(levels) == 2:
        low, dear = levels
        blocks: Dict[int, List[Tuple[int, int]]] = {}
        for d in span:
            blocks.setdefault(d.weekday(), _dear_blocks(by_day[d], dear))
        week = next((blocks[w] for w in range(5) if len(blocks[w]) == 1), None)
        if week is not None:
            found.append((StaticTariffProvider(
                peak_rate=dear, off_peak_rate=low, export_rate=export_rate,
                peak_start=week[0][0], peak_end=week[0][1]),
                "static, two rates"))
        found.append((CalendarTariffProvider(
            None,  # type: ignore[arg-type]  # rules only: it never asks Home Assistant
            peak_rate=dear, off_peak_rate=low, export_rate=export_rate,
            rules=_calendar_rules(blocks)), "calendar, two rates"))
    for provider, what in found:
        if all(abs(float(provider.get_price_at(_aware(datetime.combine(
                d, datetime.min.time()) + timedelta(hours=h)))) - by_day[d][h])
               < _PRICE_EPS for d in span for h in range(HOURS)):
            return provider, what, None
    feed = _Prices(day_prices)
    mean = sum(by_day[first]) / HOURS
    return (DynamicTariffProvider(
        feed,  # type: ignore[arg-type]  # the one thing it asks Home Assistant for is the price sensor
        price_entity=_PRICE_ENTITY, export_rate=export_rate,
        cheap_threshold=cfg.get("cheap_price_threshold", 0.15),
        expensive_threshold=cfg.get("expensive_price_threshold", 0.35),
        classification_mode=cfg.get("tariff_classification_mode",
                                    "percentile"),
        # the rate a home on these prices would have typed in
        fallback_price=mean), "dynamic (hourly prices)", feed)


def tariff_level(provider: Any) -> Optional[str]:
    """The cycle's price level, as ``_build_fleet_cycle_state`` reads it:
    the compared level, else the word for why there is none."""
    if provider is None or not getattr(provider, "available", True):
        return None
    level = PriceView(provider).compared_level()
    level = getattr(level, "value", level)
    return level if isinstance(level, str) else absence_word(provider)


# ── the coordinator's own rules on recorded hours ─────────────────────

class _Sun:
    """Sunrise and sunset of the recorded day."""

    def __init__(self) -> None:
        self.rise = DEFAULT_SUNRISE
        self.down = _NO_SUN_SET

    def get_sunrise_time(self) -> str:
        return f"{self.rise:02d}:00"

    def get_sunset_plus_10_time(self) -> str:
        return f"{self.down:02d}:00" if self.down < HOURS else "23:59"


class _Use:
    """The house use still to come: the recorded hours."""

    def __init__(self, home_kwh_at: Callable[[datetime], float]) -> None:
        self._at = home_kwh_at

    def predict_consumption_24h(self, start: datetime) -> List[float]:
        base = _wall(start).replace(minute=0, second=0, microsecond=0)
        # SEM reads 0 W as "no data": an hour with no use reads 1 W
        return [max(1.0, 1000.0 * self._at(base + timedelta(hours=i)))
                for i in range(HOURS)]


class _Limit(LoadManagementCoordinator):
    """The load manager's limit, from the settings as it reads them. Never
    started: only its limit and levels are asked."""

    def __init__(self, cfg: Mapping[str, Any], limit_kw: float) -> None:
        vars(self).update(
            _enabled=True, _target_peak_limit=float(limit_kw),
            _warning_level=cfg.get("warning_peak_level",
                                   DEFAULT_WARNING_PEAK_LEVEL),
            _emergency_level=cfg.get("emergency_peak_level",
                                     DEFAULT_EMERGENCY_PEAK_LEVEL),
            # (#1528) SEM's own margin: no setting holds one any more
            _hysteresis=DEFAULT_PEAK_HYSTERESIS,
            # "no limit" in the settings is no limit here, as live
            _peak_unlimited=bool(cfg.get("peak_limit_unlimited",
                                         DEFAULT_PEAK_LIMIT_UNLIMITED)),
            _operator_cap_kw=None, _devices_shed=[],
            _logged_ladder_repair=True)


class _Home(SEMCoordinator):
    """A coordinator that is never started: no Home Assistant, no devices,
    no cycle. It holds only what the hold rules read, so its own methods
    (``_peak_hold_inputs``, ``_track_dear_hold``, ``_track_save_for_dear``
    and the ones they call) run as they do live."""

    def __init__(self, cfg: Mapping[str, Any], params: SimParams,
                 provider: Any, use: _Use) -> None:
        limit = (_Limit(cfg, float(params.peak_limit_kw))
                 if params.peak_limit_kw and cfg.get(
                     "load_management_enabled",
                     DEFAULT_LOAD_MANAGEMENT_ENABLED) else None)
        vars(self).update(
            hass=None, config=dict(cfg), _tariff_provider=provider,
            time_manager=_Sun(), _predictor=use, _load_manager=limit,
            _forecast_reader=SimpleNamespace(forecast_data=ForecastData()),
            # the allowance the hour model's view carries
            _peak_slot_allowed_w=_allowed_w(params),
            # one pack, as the hour model has it
            battery_control_slugs=("sim",),
            _pack_kwh=float(params.capacity_kwh))

    @property
    def battery_capacity_kwh(self) -> float:
        """The what-if's pack."""
        return float(vars(self)["_pack_kwh"])


class HoldMaker:
    """The sink verdicts for each hour of one stretch (``VerdictsAt``).

    ``days``: the stretch, priced. ``plain``: their ``MODEL_BALANCE``
    results, the hours as the hour model read them. ``prices_after``: the
    import prices of a day after the stretch (``None``: the last day's).

    One maker serves one run: it carries what SEM carries from cycle to
    cycle (the trackers, the peak hold's let-go state, the price levels
    already shown). ``held`` counts the held hours per day and kind."""

    def __init__(self, days: Sequence[HourlyDay], plain: Sequence[DayResult],
                 params: SimParams, cfg: Mapping[str, Any], *,
                 prices_after: Optional[
                     Callable[[_date], Sequence[float]]] = None) -> None:
        if not days or len(days) != len(plain):
            raise ValueError("one plain result per day is needed")
        self._first = _date.fromisoformat(days[0].date)
        self._days = len(days)
        self._solar = [float(r["solar"]) for res in plain for r in res.hours]
        self._house = [float(h) for day in days for h in day.home]
        self._price = [float(r["import_rate"])
                       for res in plain for r in res.hours]
        self._prices_after = prices_after
        self._cap = float(params.capacity_kwh)
        self._cfg = sim_config(cfg, params)
        export = float(plain[0].hours[0]["export_rate"])
        self.provider, self.tariff, self._feed = tariff_for(
            self._day_prices, self._first, self._days, export_rate=export,
            cfg=self._cfg)
        self._home: Any = _Home(self._cfg, params, self.provider,
                                _Use(self._house_at))
        self.held: Dict[str, Dict[str, int]] = {}

    # the recorded hours, by time
    def _day(self, d: _date) -> int:
        return min(self._days - 1, max(0, (d - self._first).days))

    def _day_prices(self, d: _date) -> Sequence[float]:
        if self._prices_after is not None and (d - self._first).days >= self._days:
            return self._prices_after(d)
        i = self._day(d) * HOURS
        return self._price[i:i + HOURS]

    def _house_at(self, t: datetime) -> float:
        return self._house[self._day(t.date()) * HOURS + t.hour]

    def _sun_of(self, d: _date) -> List[float]:
        i = self._day(d) * HOURS
        return self._solar[i:i + HOURS]

    def _set_hour(self, now: datetime, hour: SimHour) -> None:
        """The facts of this hour: the sun frame, the forecast, the price
        the provider reads."""
        wall = _wall(now)
        today = self._sun_of(wall.date())
        lit = [h for h in range(HOURS) if today[h] >= SUNRISE_KWH]
        sun = self._home.time_manager
        sun.rise, sun.down = ((lit[0], lit[-1] + 1) if lit
                              else (DEFAULT_SUNRISE, _NO_SUN_SET))
        self._home._forecast_reader.forecast_data = ForecastData(
            available=True, last_update=now, source="recorded",
            forecast_today_kwh=sum(today),
            forecast_remaining_today_kwh=sum(today[wall.hour:]),
            forecast_tomorrow_kwh=sum(
                self._sun_of(wall.date() + timedelta(days=1))))
        self.provider.export_rate = float(hour.export_rate)
        if self._feed is not None:
            self._feed.set_hour(now)

    def inputs(self, hour: SimHour, state: SimState) -> Dict[str, Any]:
        """The keyword arguments of ``sink_verdicts`` for this hour, in the
        order the coordinator gathers them. Call inside ``clock``."""
        home, cfg, provider = self._home, self._cfg, self.provider
        price = tariff_price_at(provider, dt_util.now())
        if price is None or abs(price - float(hour.import_rate)) > _PRICE_EPS:
            raise ValueError(
                f"{hour.start:%Y-%m-%d %H}:00 the tariff ({self.tariff}) "
                f"gives {price}, the bill counts {hour.import_rate}")
        # the one reading the hold rules take from the cycle's power
        power: Any = SimpleNamespace(
            battery_soc=100.0 * state.soc_kwh / self._cap if self._cap else 0.0,
            battery_soc_known=True, battery_soc_unavailable=False)
        return dict(
            now=dt_util.now(),
            tariff_level=tariff_level(provider),
            upcoming=getattr(provider.get_tariff_data(),
                             "upcoming_prices", None),
            export_rate=float(provider.get_current_export_rate()),
            export_rate_known=True,
            export_guard_enabled=False,
            house_sink_enabled=bool(
                cfg.get("battery_house_sink_enabled", False)),
            morning_window_enabled=False,
            departure=None,
            morning_hours=float(
                cfg.get("ev_morning_window_hours", 2.0) or 2.0),
            forecast_refills_pack=home._forecast_refills_pack(),
            **home._peak_hold_inputs(power),
            keep_full=_keep_full_now(home),
            **_dear_hold_of(home, power).verdict_inputs(),
            **_save_inputs(home, power),
        )

    def __call__(self, hour: SimHour, state: SimState) -> Mapping[str, Any]:
        now = _aware(hour.start)
        self._set_hour(now, hour)
        with clock(now), _loud():
            inputs = dict(self.inputs(hour, state))
            verdicts = sink_verdicts(export_rate=inputs.pop("export_rate"),
                                     **inputs)
            self._home._note_peak_hold(verdicts.get("house"))
        kind = hold_kind(verdicts.get("house"))
        if kind is not None:
            day = self.held.setdefault(f"{hour.start:%Y-%m-%d}", {})
            day[kind] = day.get(kind, 0) + 1
        return verdicts
