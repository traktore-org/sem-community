"""Dynamic electricity tariff providers for Solar Energy Management.

Supports:
- StaticTariffProvider: Fixed HT/NT rates (current behavior)
- DynamicTariffProvider: Reads from Tibber, Nordpool, or aWATTar HA integrations
- SpotMarketProvider: EPEX SPOT prices via Tibber/aWATTar HACS

Used by EnergyCalculator for accurate cost calculations and by
SurplusController for price-responsive device control.
"""

from __future__ import annotations

import logging
import math
import re
from abc import ABC, abstractmethod
from bisect import bisect_left, bisect_right
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from enum import Enum
from typing import Any, Dict, List, Optional, Tuple, TYPE_CHECKING, cast

from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from .value_layer import NO_VALUE, ValueSettings
from ..coordinator.units import finite_float

if TYPE_CHECKING:
    from homeassistant.core import State

_LOGGER = logging.getLogger(__name__)


def _quantile_index(n: int, q: float) -> int:
    """Nearest-rank index of quantile ``q`` in a sorted list of ``n``.

    Plain nearest-rank — good enough for 24/48-point arrays; avoids a
    numpy dependency. Shared by the breakpoint picker and the
    classifier so the two can never disagree about where p75 sits
    (#728).
    """
    if n <= 0:
        return 0
    return max(0, min(n - 1, int(round(q * (n - 1)))))


def _as_local(timestamp: datetime) -> datetime:
    """Convert an aware ``timestamp`` to HA's local tz.

    Naive datetimes pass through unchanged (same contract as
    ``_local_date`` — old tests and call sites build naive clocks).
    """
    if timestamp.tzinfo is None:
        return timestamp
    return dt_util.as_local(timestamp)


def _local_date(timestamp: datetime) -> date:
    """Return the calendar date of ``timestamp`` in HA's local tz.

    #359: providers vary on what tz they emit — Tibber uses local,
    Nordpool is often UTC. A bare ``timestamp.date()`` on a UTC-tagged
    datetime returns the UTC date, which silently mismatches the local
    ``today`` (Europe/Amsterdam, +02:00 in summer) and empties the
    'today's prices' array → percentile breaks return None → static
    thresholds apply → €0.30 reported as ``normal`` (RienduPre).

    Naive datetimes (no tz info) pass through unchanged so old tests
    and call sites that build their own clocks aren't disturbed.
    """
    return _as_local(timestamp).date()


# Recognised day-keyed price-array attributes. Each accepts BOTH a list
# of ``{start, value}``-style dicts AND a *flat numeric* list anchored at
# the day's local midnight (#732). Exposed as a constant so the parity
# guard (``test_732_flat_price_array``) derives its cases from the real
# vocabulary instead of a hand-retyped copy that can drift (BUG_CLASSES
# class 24).
DAY_KEYED_PRICE_ATTRS: Tuple[str, ...] = (
    "prices_today", "prices_tomorrow", "today", "tomorrow",
    "prices", "today_raw", "tomorrow_raw", "raw_today", "raw_tomorrow",
    # (#1562) Energy Hub Poland: a map of hour (0–23) to price
    "today_prices", "tomorrow_prices",
)

# (#1051) ENTSO-e (JaccoR/hass-entso-e) is found by its registry platform,
# never by an entity id: an entity name given in its setup goes into every
# id. It splits what SEM reads over two sensors (v0.7.5, the rig's
# ``entsoe`` capture): the price now sits on the one whose unique id ends in
# its ``current_price`` key and carries no curve; the day-ahead arrays
# (``prices`` / ``prices_today`` / ``prices_tomorrow``) sit on its average
# sensor, whose state is the day's average and not a price to pay now.
ENTSOE_PLATFORM = "entsoe"

# The price a slot dict carries, in order of preference. ``all_in`` first
# (#1051, Belgian price sensors): those slots also carry ``energy``,
# ``network`` and ``taxes`` parts, and only ``all_in`` is what a home pays.
SLOT_PRICE_KEYS: Tuple[str, ...] = ("all_in", "total", "price", "value")


def _slot_price(item: Dict[str, Any], keys: Tuple[str, ...] = SLOT_PRICE_KEYS) -> Any | None:
    """The first price key present in a slot dict, else ``None``."""
    for k in keys:
        if item.get(k) is not None:
            return item[k]
    return None
ENTSOE_CURRENT_PRICE_KEY = "current_price"


def _flat_list_base(key: str) -> Optional[datetime]:
    """Local midnight anchoring a *flat numeric* price array under ``key``.

    Nordpool's own ``today`` / ``tomorrow`` attributes — and the many
    template/derivative sensors that mirror them (#732: sensor names an
    ``elpris_sem_inkl_tariffer``-style DK proxy) — expose a bare list of
    floats (one value per slot, counted from that day's local midnight),
    NOT a list of ``{start, value}`` dicts. The day is unambiguous from
    the key name, so the array can be anchored without a per-element
    timestamp. Ambiguous keys (a bare ``prices`` with no day reference)
    return ``None`` and keep accepting only the dict shape — guessing a
    day would silently mis-date the whole percentile distribution.

    Uses the ``dt_util.now().replace(...)`` idiom (not
    ``start_of_local_day``) so it aligns exactly with how the tariff
    tests build their expected timestamps.
    """
    midnight = dt_util.now().replace(hour=0, minute=0, second=0, microsecond=0)
    if "tomorrow" in key:
        return midnight + timedelta(days=1)
    if "today" in key:
        return midnight
    return None


def _flat_list_interval(n: int) -> timedelta:
    """Slot spacing implied by a flat array of ``n`` values for one day.

    24 → hourly, 48 → 30-min, 96 → 15-min (the three real day-ahead
    market granularities). The bands absorb 23/25-length DST days as
    hourly and 92/100-length DST days as 15-min.
    """
    if n <= 26:
        return timedelta(hours=1)
    if n <= 50:
        return timedelta(minutes=30)
    return timedelta(minutes=15)


#: (#1562) price-map keys that name a slot of the day the attribute name
#: gives: an hour as text ("7", "13") and a clock time ("13:15", "13:15:00").
#: Written out, not ``time.fromisoformat``: on Python 3.14 that reads "24:00"
#: as 00:00, "1315" as 13:15 and "13" as 13:00, so a 1–24 count would land
#: one hour early instead of being refused.
_HOUR_TEXT_KEY = re.compile(r"[0-9]{1,2}")
_CLOCK_TEXT_KEY = re.compile(r"([01][0-9]|2[0-3]):([0-5][0-9])(?::([0-5][0-9]))?")


def _map_key_time(key: Any, day_base: Optional[datetime]) -> Optional[datetime]:
    """(#1562) The slot start a price-map key names, or ``None`` when the key
    cannot be read.

    An hour of the day (``13``, or ``"13"`` once the map went through JSON)
    and a clock time (``"13:15"``) need the day the attribute name gives;
    a full timestamp (``"2026-12-28T13:00:00+01:00"`` or a ``datetime``)
    carries its own. An hour outside 0–23 is a 1–24 count or no hour at
    all, and a date with no time is a day, not a slot: both are refused.
    The hour is the wall-clock hour of HA's time zone, as for a flat list.
    """
    if isinstance(key, bool):
        return None
    if isinstance(key, datetime):
        return key
    if isinstance(key, str):
        text = key.strip()
        if _HOUR_TEXT_KEY.fullmatch(text):
            key = int(text)
        elif "T" in text or " " in text:
            try:
                return datetime.fromisoformat(text)
            except ValueError:
                return None
        else:
            clock = _CLOCK_TEXT_KEY.fullmatch(text)
            if clock is None or day_base is None:
                return None
            return day_base + timedelta(hours=int(clock[1]),
                                        minutes=int(clock[2]),
                                        seconds=int(clock[3] or 0))
    if isinstance(key, int) and day_base is not None and 0 <= key <= 23:
        return day_base + timedelta(hours=key)
    return None


def _parse_price_map(
    price_map: Mapping[Any, Any], day_base: Optional[datetime],
) -> List[Tuple[datetime, float]]:
    """(#1562) ``(timestamp, price)`` pairs from a map of slot → price.

    Energy Hub Poland keeps ``today_prices: {0: 0.52, 1: 0.48, …}``. One key
    it cannot read refuses the whole map: a map that mixes in another kind
    of key (``average``, an hour 24) follows a rule SEM does not know, and
    no curve beats a wrong one. A slot with no price (``None``, text, a
    bool) is skipped by its own key, so the other slots keep their time.

    Left open: hour keys carry no date, so a provider that moves tomorrow
    into today a few minutes after midnight is read one day off until it
    does, as a flat list is (#732). The name is the only date there is.
    """
    out: List[Tuple[datetime, float]] = []
    for key, raw in price_map.items():
        when = _map_key_time(key, day_base)
        if when is None:
            return []
        if raw is None or isinstance(raw, bool):
            continue
        try:
            out.append((when, finite_float(raw)))
        except (ValueError, TypeError, OverflowError):
            continue
    return out


def _parse_day_keyed(attrs: Any) -> Tuple[List[Tuple[datetime, float]], Optional[str]]:
    """``(timestamp, price)`` pairs from the day-keyed arrays in ``attrs``,
    and the first key that yielded any.

    One parser for every curve SEM reads (#1162): the import price and the
    feed-in price come from the same integrations in the same shapes, so a
    second copy would drift the day one of them learns a new shape.

    Three shapes under every name (class 34): a list of slot dicts, a flat
    list of numbers (#732) and a map of slot → price (#1562).
    """
    out: List[Tuple[datetime, float]] = []
    first_key: Optional[str] = None
    for key in DAY_KEYED_PRICE_ATTRS:
        price_list = attrs.get(key, [])
        if isinstance(price_list, Mapping):
            out.extend(_parse_price_map(price_list, _flat_list_base(key)))
            if out and first_key is None:
                first_key = key
            continue
        if not isinstance(price_list, list):
            continue
        flat_base = _flat_list_base(key)
        # A flat numeric array is anchored by INDEX from the day's
        # midnight, so its length must be one day's worth of slots.
        # >96 (finer than 15-min for a single day) means it
        # concatenates multiple days or is malformed: the length→
        # granularity heuristic can't tell "one day, fine" from "many
        # days, coarse", so refuse to guess rather than silently pack
        # N days into one (#732 review). Dict items in an over-long
        # list still parse — they carry their own timestamps.
        flat_ok = flat_base is not None and len(price_list) <= 96
        flat_interval = _flat_list_interval(len(price_list))
        for idx, item in enumerate(price_list):
            if isinstance(item, dict):
                # Timestamp key vocabulary — ``time`` (ENTSO-E) and
                # ``hour`` (NL template sensors) beside ``start`` /
                # ``startsAt``; price keys ``total`` / ``price`` /
                # ``value`` (``value`` also covers Nordpool raw_*).
                ts = (
                    item.get("start")
                    or item.get("startsAt")
                    or item.get("time")
                    or item.get("hour")
                )
                price = _slot_price(item)
                if ts and price is not None:
                    try:
                        dt = datetime.fromisoformat(ts) if isinstance(ts, str) else ts
                        # (#1562) "nan" parses as a float and then fails
                        # every compare: not a price
                        out.append((dt, finite_float(price)))
                    except (ValueError, TypeError, OverflowError):
                        continue
            elif flat_ok and not isinstance(item, bool):
                # Flat numeric list (#732): the index IS the slot,
                # counted from the day's local midnight. ``enumerate``
                # keeps the positional index so null/gap padding
                # (Nordpool leaves ``None`` for unpublished hours) is
                # skipped without shifting the remaining slots.
                try:
                    val = finite_float(item)
                except (ValueError, TypeError, OverflowError):
                    continue
                out.append((flat_base + flat_interval * idx, val))  # type: ignore[arg-type,operator]  # flat_ok means both are known
        if out and first_key is None:
            first_key = key
    return out, first_key


def _parse_forecast_list(attrs: Any) -> Tuple[List[Tuple[datetime, float]], Optional[str]]:
    """``(timestamp, price)`` pairs from a ``forecasts`` / ``rates`` array
    (Amber Electric, Octopus Energy, any array of price dicts), and the key.

    The first non-empty attribute wins, parsed or not — the shape the import
    reader always had (#1162 moved it here unchanged).
    """
    out: List[Tuple[datetime, float]] = []
    for attr_key in ("forecasts", "rates"):
        forecast_list = attrs.get(attr_key, [])
        if isinstance(forecast_list, list) and forecast_list:
            for item in forecast_list:
                if not isinstance(item, dict):
                    continue
                ts = item.get("start_time", item.get("start", item.get("startsAt")))
                price = _slot_price(item, ("per_kwh", "all_in", "price",
                                           "total", "value", "value_inc_vat"))
                if ts and price is not None:
                    try:
                        dt = datetime.fromisoformat(ts) if isinstance(ts, str) else ts
                        out.append((dt, finite_float(price)))
                    except (ValueError, TypeError, OverflowError):
                        continue
            return out, (attr_key if out else None)
    return out, None


class PriceLevel(Enum):
    """Electricity price classification."""
    NEGATIVE = "negative"
    VERY_CHEAP = "very_cheap"
    CHEAP = "cheap"
    NORMAL = "normal"
    EXPENSIVE = "expensive"
    VERY_EXPENSIVE = "very_expensive"


@dataclass
class PricePoint:
    """A single price point."""
    timestamp: datetime
    price: float  # Price per kWh in local currency
    currency: str = "CHF"
    #: ``None`` when the classifier had nothing to compare this price
    #: against (#994). A slot with no reference carries no word.
    level: Optional[PriceLevel] = PriceLevel.NORMAL
    #: …and WHICH absence, frozen with the slot. A single provider-level
    #: attribute described whichever read ran last, so a slot declined at
    #: 10:30 for want of points was later relabelled "flat" once the cache
    #: had grown into a flat day — the same diagnostic-as-side-effect
    #: defect this issue fixed for ``classifier_path``, one field along.
    level_absence: Optional[str] = None


#: (#994) What SEM publishes instead of a comparative level, and WHY there
#: is none. "unknown" used to cover both and reads, in Home Assistant, like a
#: broken sensor — so the two cases that actually differ now say so.
#:
#: ``flat`` — the comparison WAS made and the hours do not differ. A single
#: rate, two equal rates, a weekend under HT/NT, a day with no spread. This
#: is an answer, and on a flat contract it is the final one.
#: ``no_prices`` — the comparison could NOT be made. No curve cached yet,
#: fewer than four points, a price entity that will not read. This one is
#: worth a user's attention; the other is just their contract.
LEVEL_FLAT = "flat"
LEVEL_NO_PRICES = "no_prices"

#: How far p10 and p90 must sit apart, as a FRACTION of the largest price
#: in the window, before a day counts as having a price difference at all.
#: 3 % lands on the previous hard-coded 1 ct/kWh for a 0.30 EUR tariff, so
#: European installs keep the buckets #728 gave them; every other currency
#: stops being measured with a European ruler.
FLAT_DAY_SPREAD_FRACTION: float = 0.03

#: (#1418) How far ``upcoming_prices`` reaches: the slot in progress plus
#: this much TIME. It was 48 points, which is two days of hourly prices
#: but only 12 h of 15-minute prices: every reader of the curve, the price
#: chart first, lost tomorrow there. 48 h keeps the hourly list as it was.
UPCOMING_PRICES_HORIZON: timedelta = timedelta(hours=48)


#: A classification path that means the level rests on nothing. The
#: percentile fallbacks, the two clock providers' refusals, a price nobody
#: could read, and the value before anything has classified at all.
def path_has_no_reference(path: str) -> bool:
    p = str(path or "")
    return (p.startswith("percentile_fallback_")
            or p.endswith("_no_comparison")
            or p in ("no_price_to_classify", "unknown"))


def absence_for_path(path: str) -> str:
    """Which absence a classifier path describes. Pure, so it can be tested.

    Only ever applied to the path returned BY the call that produced the
    level — never to ``_last_classifier_path`` read back off the instance
    afterwards, which is the staleness this issue also fixed.
    """
    p = str(path or "")
    if p.startswith("percentile_fallback_flat_day"):
        return LEVEL_FLAT
    if p.endswith("_no_comparison"):
        return LEVEL_FLAT
    return LEVEL_NO_PRICES

#: The levels that mean "better than the other hours", and "worse". They live
#: beside the enum they are made of so every module can reach them without an
#: import cycle; ``coordinator.price_signal`` re-exports them as the
#: vocabulary's public surface. Six hand-typed copies existed before #994 and
#: one had already drifted — there is one pair now.
CHEAP_LEVELS = (PriceLevel.CHEAP, PriceLevel.VERY_CHEAP, PriceLevel.NEGATIVE)
EXPENSIVE_LEVELS = (PriceLevel.EXPENSIVE, PriceLevel.VERY_EXPENSIVE)


@dataclass
class TariffData:
    """Current tariff information."""
    current_import_rate: float = 0.0
    current_export_rate: float = 0.0
    #: (#994) ``None`` when no comparison stands behind a level — the
    #: state Tibber's own enum has ("missing data") and SEM had dropped.
    price_level: Optional[PriceLevel] = PriceLevel.NORMAL
    #: …and which of the two absences it is, set by the provider AT the
    #: moment it declines. Not re-derived from ``classifier_path`` later:
    #: reading a side-effect string back to answer a different question is
    #: bug class 103, found on the rig in this same issue.
    level_absence: str = LEVEL_NO_PRICES
    currency: str = "CHF"
    provider: str = "unknown"
    is_dynamic: bool = False

    # Price windows
    next_cheap_window_start: Optional[datetime] = None
    next_cheap_window_end: Optional[datetime] = None
    next_expensive_window_start: Optional[datetime] = None

    # Today's price range
    today_min_price: Optional[float] = None
    today_max_price: Optional[float] = None
    today_avg_price: Optional[float] = None

    # Upcoming prices
    upcoming_prices: List[PricePoint] = field(default_factory=list)

    # #359 follow-up — diagnostic: which classifier path produced the
    # current ``price_level``. Exposed as the ``tariff_classifier_path``
    # sensor attribute so users hitting RienduPre's
    # derivative-entity-without-prices_today scenario can see WHY their
    # classification is NORMAL instead of filing a duplicate bug.
    # Values:
    #   percentile_active(p10=0.14,p25=..,p75=..,p90=..)
    #   percentile_fallback_cache_empty
    #   percentile_fallback_too_few_prices(n=3)
    #   percentile_fallback_flat_day(spread=0.0008)
    #   static_fixed_cutoffs
    #   negative_price_shortcircuit
    classifier_path: str = "unknown"

    # (#1077) The value layer. ``current_export_rate`` above is the export
    # VALUE (net of the per-kWh fee); these say where the fee stands. Read
    # by the diagnose action.
    feed_in_fee_rate: float = 0.0
    export_ytd_kwh: float = 0.0
    next_fee_tier_kwh: Optional[float] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "tariff_current_import_rate": round(self.current_import_rate, 4),
            "tariff_current_export_rate": round(self.current_export_rate, 4),
            "tariff_price_level": (self.price_level.value
                                   if self.price_level is not None
                                   else self.level_absence),
            "tariff_currency": self.currency,
            "tariff_provider": self.provider,
            "tariff_is_dynamic": self.is_dynamic,
            "tariff_classifier_path": self.classifier_path,
            "tariff_next_cheap_start": (
                self.next_cheap_window_start.isoformat()
                if self.next_cheap_window_start else None
            ),
            "tariff_next_cheap_end": (
                self.next_cheap_window_end.isoformat()
                if self.next_cheap_window_end else None
            ),
            "tariff_today_min_price": (
                round(self.today_min_price, 4) if self.today_min_price is not None else None
            ),
            "tariff_today_max_price": (
                round(self.today_max_price, 4) if self.today_max_price is not None else None
            ),
            "tariff_today_avg_price": (
                round(self.today_avg_price, 4) if self.today_avg_price is not None else None
            ),
        }


class TariffProvider(ABC):
    """Base class for tariff providers."""

    #: (#1077) What a kWh is worth on each side — tax, VAT, markup on the
    #: import price; the feed-in fee off the export price. Class defaults
    #: so a provider built any way (``__new__`` in tests included) answers
    #: with today's prices until the coordinator hands it real settings.
    value_settings: ValueSettings = NO_VALUE
    #: (#1077) kWh exported this calendar year, for the tiered feed-in fee.
    #: Fed each cycle by the coordinator from the yearly export counter.
    export_ytd_kwh: float = 0.0

    def _import_value(self, price: float, surcharge: float = 0.0) -> float:
        """(#1077) The price a sensor or rate table reports → what a bought
        kWh costs. All value fields at 0 returns ``price + surcharge``."""
        return self.value_settings.import_value(price, surcharge)

    def _grid_import_surcharge(self) -> float:
        """Return the configured per-kWh import surcharge, defaulting off."""
        return getattr(self, "grid_import_surcharge", 0.0)

    def import_rate_for(self, price: float) -> float:
        """(#1501) A price from the tariff's price list → what a bought kWh
        costs: the basis of ``get_current_import_rate`` and ``get_price_at``.
        Every price SEM shows from the list goes through here, so the chart's
        future and the sensor's value (its past) never differ by the fees."""
        return self._import_value(price, self._grid_import_surcharge())

    def published_curve(self, data: "TariffData") -> List[Dict[str, Any]]:
        """(#1501) ``upcoming_prices`` as the price sensor's ``upcoming``:
        ``[{"t", "price", "level"}]``, each price on the sensor's own basis.

        The list itself stays raw (levels, order and the sell break-even read
        it). Published raw, the chart drew the past with fees (the sensor's
        history) and the future without, a drop at "now"."""
        return [
            {"t": p.timestamp.isoformat(),
             "price": round(self.import_rate_for(p.price), 4),
             # (#994) None is a value the price card must render,
             # not an AttributeError that drops the whole curve.
             "level": (p.level.value if p.level is not None
                       else (getattr(p, "level_absence", None)
                             or data.level_absence))}
            for p in (data.upcoming_prices or [])
        ]

    def _export_value(self, spot_export: float) -> float:
        """(#1077) The export price SEM read → what a sold kWh earns."""
        return self.value_settings.export_value(
            spot_export, self.export_ytd_kwh)

    def get_current_spot_export_rate(self) -> float:
        """(#1077) The export price before the feed-in fee — what
        ``get_current_export_rate`` returned before the value layer. The
        dynamic provider reads its feed-in entity here."""
        return self.get_current_export_rate()

    def feed_in_fee_rate(self) -> float:
        """(#1077) The feed-in fee on the next exported kWh."""
        return self.value_settings.fee_rate(self.export_ytd_kwh)

    def _value_fields(self, data: "TariffData") -> "TariffData":
        """(#1077) The value layer's own numbers on the tariff snapshot."""
        data.feed_in_fee_rate = self.feed_in_fee_rate()
        data.export_ytd_kwh = float(self.export_ytd_kwh or 0.0)
        data.next_fee_tier_kwh = self.value_settings.next_tier_kwh(
            data.export_ytd_kwh)
        return data

    #: (#1487) True when the import price is one typed number all day and
    #: all week: only then can a typed price elsewhere be the same price.
    is_flat_import: bool = False

    def current_rate_is_read(self, side: str) -> bool:
        """(#1487) Is the current ``import`` / ``export`` rate a price that
        was read or set by the user, not a stand-in? A fixed or calendar
        tariff always is. HA's Energy dashboard counts money with the price
        sensors, so a stand-in must not look like a price there."""
        return True

    @abstractmethod
    def get_current_import_rate(self) -> float:
        """Get current import price per kWh."""

    @abstractmethod
    def get_current_export_rate(self) -> float:
        """Get current export price per kWh."""

    @abstractmethod
    def get_price_level(self) -> Optional[PriceLevel]:
        """Classify current price level."""

    @abstractmethod
    def get_tariff_data(self) -> TariffData:
        """Get complete tariff information."""

    @abstractmethod
    def get_price_at(self, when: datetime) -> Optional[float]:
        """Get price at a specific time (for planning)."""

    def get_export_rate_at(self, when: datetime) -> float:
        """Export price at a specific time (for planning, #1162).

        Default: the export rate now — a static or calendar tariff pays one
        feed-in rate all day. ``DynamicTariffProvider`` reads its feed-in
        entity's curve.
        """
        return self.get_current_export_rate()

    def effective_import_floor(self, raw_min: float) -> float:
        """All-in equivalent of a raw forecast minimum (#531).

        Default identity — static/flat tariffs already report all-in
        rates. :class:`DynamicTariffProvider` overrides this to correct a
        raw-spot forecast curve up to the live all-in import rate.
        """
        return raw_min

    def get_price_level_at(self, when: datetime) -> Optional[PriceLevel]:
        """The price LEVEL a given moment would classify as (#638).

        The energy plan packs cheap-hours loads only into slots whose
        level execution's ``price_is_cheap`` gate would actually fire on —
        this accessor is the shared source of that truth. ``None`` =
        unknown (no data / provider cannot say): the planner treats it as
        not-cheap, conservatively.
        """
        return None

    def known_until(self) -> Optional[datetime]:
        """(#1372) The end of the prices this provider knows; ``None`` = no
        limit. A clock rule answers for any hour, so it has none; a forecast
        ends where its last point ends. ``PriceView`` calls an hour past it
        UNKNOWN."""
        return None

    def price_changes(self, start: datetime, end: datetime) -> List[datetime]:
        """(#1456) The moments in ``(start, end)`` where ``get_price_at``
        or the price level changes.

        A planner prices a slot by its start. A slot that holds a change
        is split there (``day_ledger.next_slot_end``), so no slot holds two
        prices. Default: none. ``StaticTariffProvider`` changes only on the
        whole hour, which every slot grid already has.
        """
        return []

    def get_rate_level_at(self, when: datetime) -> Optional[PriceLevel]:
        """(#1310) Which of the tariff's own rates an hour is at, as a level.

        The plan card's cheap band, the tomorrow preview and Assist read
        this one. ``get_price_level_at`` also asks whether the hour's DAY
        holds a dearer rate (#994), so a weekend at the off-peak rate has
        no level there: nothing waits for a cheaper hour on such a day.
        (#1362) The battery hold is the one reader in execution that asks
        this word too: it keeps the pack through that weekend for Monday
        while the coming sun still fits into it
        (``sink_verdicts.keeps_for_dear_hour``). On a
        timeline that runs into Monday, that answer drew Monday 00:00 as
        cheap and Sunday 22:00 not, at the same price. A dynamic tariff's
        level is already the hour's own word, so the default is that.
        """
        return self.get_price_level_at(when)

    # (#1310) Marks the default: ``day_ledger.rate_cheap_fn`` then reuses the
    # gate's answer per slot. An override does not carry it.
    get_rate_level_at.same_as_price_level = True  # type: ignore[attr-defined]  # a mark on the function, read by day_ledger

    def has_cheap_rate(self) -> bool:
        """(#1385) Can this tariff call any hour cheap at all?

        Asked by the charge-mode select: "Solar + cheapest hours" needs
        cheap hours to wait for. The answer is about the tariff, not about
        today: a weekend at one rate does not take it away. (A calendar's
        holiday sensor still makes every hour off-peak while it is on.)
        Default: no.
        """
        return False

    def has_fixed_cheap_rate(self) -> bool:
        """(#1387) A fixed schedule of cheap hours (a two-rate tariff, a
        calendar), not a moving price. Default: no. A dynamic tariff says no
        here though ``has_cheap_rate`` says yes: its cheap hours are the
        classifier's, hour by hour."""
        return False

    #: (#1362) The two break-even rates below ask ``get_price_at`` once per
    #: quarter hour: a calendar's windows start on the quarter hour.
    RATE_STEP = timedelta(minutes=15)

    def _next_steps(self, now: datetime, hours: float) -> Any:
        """(#1362) Local moments, one per ``RATE_STEP``, from the first step
        after ``now`` for ``hours``. Stepped in UTC, so a clock change
        neither skips nor repeats an hour."""
        step_s = int(self.RATE_STEP.total_seconds())
        start = dt_util.as_utc(now)
        start = start - timedelta(seconds=start.timestamp() % step_s)
        if start < dt_util.as_utc(now):
            start += self.RATE_STEP
        for i in range(int(hours * 3600 // step_s)):
            yield dt_util.as_local(start + i * self.RATE_STEP)

    def get_charge_window_rate(
        self, hours: float = 4.0, within_hours: float = 12,
    ) -> Optional[float]:
        """(#1362) Average price of the cheapest ``hours`` of the next
        ``within_hours`` — the rate a night charge pays. (#1566) The
        battery break-even asks one price step (``BREAK_EVEN_STEP_H``): the
        cheapest hour ahead, as the plan asks each hour.

        The same question ``DynamicTariffProvider`` answers from its
        series, asked here of ``get_price_at`` for a static or calendar
        tariff. ``None`` when no hour in the window has a known price.
        """
        now = dt_util.now()
        moments = list(self._next_steps(now, within_hours))
        # (#1566) The quarter in progress counts too, as in the dynamic
        # tariff's list: a charge running in it pays its price. At 06:50,
        # with the off-peak rate until 07:00, the next steps are all peak.
        if not moments or moments[0] != now:
            moments.insert(0, now)
        prices = [p for p in (self.get_price_at(t) for t in moments)
                  if p is not None]
        n = max(1, math.ceil(hours * 3600 / self.RATE_STEP.total_seconds()))
        # Fewer known quarters than the charge needs is no rate: the
        # known part may be the dear one (a helper read only until 22:00).
        if len(prices) < n:
            return None
        cheapest = sorted(prices)[:n]
        return sum(cheapest) / len(cheapest)

    def get_next_daytime_rate(
        self, peak_start: int = 7, peak_end: int = 20,
        day: Optional[date] = None,
    ) -> Optional[float]:
        """(#1362) Average price over a daytime window, the hours a night
        charge is stored for. ``day`` is the day the plan is for (the
        coordinator's: today before noon, else tomorrow); without it, the
        first daytime window still ahead.

        It read ``get_price_at`` at today's 14:00 before. At 21:00 that is
        the day just gone, and in a Polish G12w tariff 14:00 is off-peak on
        every day, so a night charge never paid. ``None`` when an hour of
        the window has no known price: half a window is not its average.
        """
        prices: List[float] = []
        for t in self._next_steps(dt_util.now(), 48):
            if day is not None and t.date() < day:
                continue
            if day is not None and t.date() > day:
                break
            if peak_start <= t.hour < peak_end:
                price = self.get_price_at(t)
                if price is None:
                    return None
                prices.append(price)
            elif prices:
                break       # the first daytime window is over
        if not prices:
            return None
        return sum(prices) / len(prices)


class StaticTariffProvider(TariffProvider):
    """Static HT/NT tariff rates.

    HT (high tariff): daytime rate (07:00-20:00 weekdays)
    NT (low tariff): nighttime/weekend rate
    """

    def __init__(
        self,
        peak_rate: float = 0.3387,   # /kWh daytime incl. VAT
        off_peak_rate: float = 0.3387,   # /kWh nighttime incl. VAT (default flat rate)
        export_rate: float = 0.075,  # /kWh feed-in
        peak_start: int = 7,   # Peak starts at 07:00
        peak_end: int = 20,    # Peak ends at 20:00
        currency: str = "CHF",
    ) -> None:
        self.peak_rate = peak_rate
        self.off_peak_rate = off_peak_rate
        self.export_rate = export_rate
        self.peak_start = peak_start
        self.peak_end = peak_end
        self.currency = currency

    @property
    def is_flat_import(self) -> bool:  # type: ignore[override]  # a property may stand for the plain attribute
        """(#1487) Day and night rate are the same number."""
        return abs(float(self.peak_rate) - float(self.off_peak_rate)) < 1e-9

    def _is_high_tariff(self, when: Optional[datetime] = None) -> bool:
        """Check if current time is in high tariff period."""
        now = when or dt_util.now()
        # Weekend is always NT
        if now.weekday() >= 5:
            return False
        return self.peak_start <= now.hour < self.peak_end

    def get_current_import_rate(self) -> float:
        return self._import_value(
            self.peak_rate if self._is_high_tariff() else self.off_peak_rate)

    def get_current_export_rate(self) -> float:
        return self._export_value(self.export_rate)

    def get_current_spot_export_rate(self) -> float:
        return self.export_rate

    def _rates_differ(self) -> bool:
        """(#994) Is there anything to compare?

        HT/NT is a real comparison — when the two rates are different
        numbers. This provider used to answer CHEAP from the CLOCK alone,
        and its own shipped defaults are equal (0.3387 = 0.3387), so a flat
        tariff was told every night that a better hour was coming. On
        @traktore-org's install (0.36 = 0.36) that held the battery at a 0 W
        discharge limit while the house imported 3.66 kWh overnight.

        Relative, not absolute: a fixed epsilon in CHF is the #359 defect,
        re-fixed twice on the config surface for a Slovak tariff (#417) and
        a Sri Lankan one three orders of magnitude away (#549).
        """
        hi, lo = float(self.peak_rate), float(self.off_peak_rate)
        mean = (abs(hi) + abs(lo)) / 2.0
        if mean <= 0.0:
            return abs(hi - lo) > 1e-9
        return (abs(hi - lo) / mean) > 0.005

    def _both_rates_occur(self, when: Optional[datetime] = None) -> bool:
        """(#994) …and does the DAY in question actually contain both?

        The rate table says two rates; a Saturday says one. HT never occurs
        at the weekend, so the day is flat in practice — and a consumer that
        holds the pack "for the expensive hours" would hold it until Monday.

        (#1362) Holding it until Monday is right when the sun does not fill
        it meanwhile: a pack that feeds the house at the cheap rate stands
        empty in Monday's dear hours. That hold asks the rate word and the
        coming sun itself (``sink_verdicts.keeps_for_dear_hour``); this
        answer, and every other reader of it, stays as it is.
        """
        now = when or dt_util.now()
        return now.weekday() < 5

    def _comparison_stands(self, when: Optional[datetime] = None) -> bool:
        return self._rates_differ() and self._both_rates_occur(when)

    def get_price_level(self) -> Optional[PriceLevel]:
        """(#994) ``None`` when no comparison stands behind the word."""
        if not self._comparison_stands():
            return None
        if self._is_high_tariff():
            return PriceLevel.NORMAL
        return PriceLevel.CHEAP

    def get_price_at(self, when: datetime) -> Optional[float]:
        return self._import_value(
            self.peak_rate if self._is_high_tariff(when) else self.off_peak_rate)

    def get_price_level_at(self, when: datetime) -> Optional[PriceLevel]:
        # The same time rule get_price_level applies now: NT = CHEAP — and
        # the same refusal when the two rates, or the day, offer nothing to
        # compare (#994).
        if not self._comparison_stands(when):
            return None
        return (PriceLevel.NORMAL if self._is_high_tariff(when)
                else PriceLevel.CHEAP)

    def get_rate_level_at(self, when: datetime) -> Optional[PriceLevel]:
        # (#1310) The rate table, not the day: a Saturday is at the
        # off-peak rate. No level when the two rates are equal, or when the
        # peak window is empty and the peak rate never applies.
        if not self._rates_differ() or self.peak_start >= self.peak_end:
            return None
        return (PriceLevel.NORMAL if self._is_high_tariff(when)
                else PriceLevel.CHEAP)

    def has_cheap_rate(self) -> bool:
        # (#1385) The same rule as ``get_rate_level_at``: two rates, and a
        # peak window that is not empty. Weeknights and weekends are then
        # at the off-peak rate.
        return self._rates_differ() and self.peak_start < self.peak_end

    def has_fixed_cheap_rate(self) -> bool:
        return self.has_cheap_rate()

    def get_tariff_data(self) -> TariffData:
        now = dt_util.now()
        # (#1077) The day's range in the same values the current rate is
        # published in. The value is monotonic in the price, so min stays
        # min; with nothing set it is the rate itself.
        peak_v = self._import_value(self.peak_rate)
        off_v = self._import_value(self.off_peak_rate)
        data = TariffData(
            current_import_rate=self.get_current_import_rate(),
            current_export_rate=self.get_current_export_rate(),
            price_level=self.get_price_level(),
            currency=self.currency,
            provider="static",
            is_dynamic=False,
            classifier_path=("static_ht_nt" if self._comparison_stands()
                             else "static_no_comparison"),
            # Static always HAS its two rates; when it declines, it is
            # because they do not differ or today holds only one of them.
            # Never "no prices" — the numbers are in the user's own config.
            level_absence=LEVEL_FLAT,
            # (#994) THE DAY, not the rate table. At the weekend only NT
            # occurs, so min == max and nothing downstream waits for an
            # expensive hour that arrives on Monday.
            today_min_price=(off_v if self._both_rates_occur()
                             else self.get_current_import_rate()),
            today_max_price=(peak_v if self._both_rates_occur()
                             else self.get_current_import_rate()),
            today_avg_price=((peak_v + off_v) / 2
                             if self._both_rates_occur()
                             else self.get_current_import_rate()),
        )
        self._value_fields(data)

        # Calculate next cheap window (next NT period)
        if self._is_high_tariff():
            # Next NT starts at ht_end today
            next_off_peak = now.replace(hour=self.peak_end, minute=0, second=0, microsecond=0)
            data.next_cheap_window_start = next_off_peak
            # Off-peak ends at peak_start next day
            data.next_cheap_window_end = (next_off_peak + timedelta(days=1)).replace(
                hour=self.peak_start
            )

        return data


class DynamicTariffProvider(TariffProvider):
    """Dynamic tariff provider reading from HA integrations.

    Supports:
    - Tibber (built-in HA integration)
    - Nordpool (HACS)
    - aWATTar (HACS)
    - Generic price sensor (any sensor with price as state)
    """

    # Known entity patterns per provider
    PROVIDER_ENTITIES = {
        "tibber": {
            "price": "sensor.electricity_price_{home}",
            "price_level": "sensor.electricity_price_{home}",
            "prices_today": "sensor.electricity_price_{home}",
        },
        "nordpool": {
            "price": "sensor.nordpool_kwh_{region}_eur_{precision}_{vat}",
            "fallback": "sensor.nordpool",
        },
        "awattar": {
            "price": "sensor.awattar",
        },
    }

    def __init__(
        self,
        hass: HomeAssistant,
        price_entity: Optional[str] = None,
        forecast_entity: Optional[str] = None,
        feedin_entity: Optional[str] = None,
        export_rate: float = 0.075,
        cheap_threshold: float = 0.15,
        expensive_threshold: float = 0.35,
        currency: str = "CHF",
        classification_mode: str = "percentile",
        fallback_price: float = 0.30,
        # Grid import surcharge: a constant per-kWh network
        # fee (e.g. 0.725 SEK/kWh) applied on top of the raw spot price for
        # every IMPORTED kWh. Explicit config only — 0 disables it. Never
        # applies to export; never mutates the raw spot series (classification,
        # ordering, scheduling and raw display all keep raw values).
        grid_import_surcharge: float = 0.0,
    ) -> None:
        self.hass = hass
        self.export_rate = export_rate
        # The wizard's NumberSelector (min=0.0) is the primary guard, but a
        # hand-edited config (or a stale entry written before the field
        # existed) could slip NaN / a negative through. Never let a corrupt
        # surcharge produce NaN or negative import cost at runtime: clamp
        # non-finite / negative values to 0.0 (off).
        self.grid_import_surcharge = self.normalize_grid_import_surcharge(
            grid_import_surcharge
        )
        self.cheap_threshold = cheap_threshold
        self.expensive_threshold = expensive_threshold
        # Last-resort import rate when the price entity is unavailable
        # AND no cached curve covers the moment. 0.30 is CHF/EUR-shaped;
        # the coordinator passes the user's configured import rate so
        # SEK/NOK/HUF installs don't get billed a nonsense constant.
        self.fallback_price = fallback_price
        # #359: switch the default classification away from the static
        # 0.15 / 0.35 CHF thresholds (worthless on Tibber-style tariffs
        # ranging 0.10–0.80) to percentile-based bucketing over today's
        # 24-hour price array. ``static`` preserved as an opt-out for
        # users with flat tariffs / spike-prone markets.
        self.classification_mode = (
            classification_mode if classification_mode in ("static", "percentile")
            else "percentile"
        )
        self.currency = currency
        self._price_entity = price_entity
        # #518: was the price entity EXPLICITLY configured by the user
        # (``dynamic_tariff_entity``), or will it be auto-discovered? A
        # user-configured entity is authoritative — its provider must stay
        # "custom" even on a momentary unavailability, never silently
        # switching to an auto-detected integration with different prices.
        self._user_configured_price = bool(price_entity)
        # Start "custom" when the user configured a price entity: the label
        # must not depend on whether detect_provider() / the Nord Pool
        # service fetch happens to run first (#518).
        self._provider_name = "custom" if self._user_configured_price else "unknown"
        self._forecast_entity: Optional[str] = forecast_entity
        self._feedin_entity: Optional[str] = feedin_entity
        # (#1162) where the feed-in forecast lives when it is not on the
        # feed-in entity itself; set by provider detection.
        self._feedin_forecast_entity: Optional[str] = None
        self._prices_cache: List[PricePoint] = []
        self._last_cache_update: Optional[datetime] = None
        # Day-ahead curve fetched via a service action (official Nord
        # Pool core integration — no attribute arrays, core#132856).
        # Filled by ``async_refresh_service_prices`` from the
        # coordinator's async update loop; consumed by
        # ``_read_prices_list`` when attribute parsing yields nothing.
        self._service_prices: List[PricePoint] = []
        self._service_prices_fetched_at: Optional[datetime] = None
        # #485 F6: failure backoff for the service fetch. Without it a
        # Nord Pool API outage meant two blocking service calls per
        # ~10s coordinator cycle for the outage's duration.
        self._service_prices_failed_at: Optional[datetime] = None
        # #485 F7: memoized result of ``_read_prices_list``. The parse
        # (fromisoformat + classify + sort + dedupe over a 100-200
        # point curve) ran 3-5× per coordinator cycle; the curve only
        # changes when the source entity updates, the service fetch
        # refreshes, or the percentile window's slot rolls over — all
        # captured in the memo key.
        self._parse_memo: Any = None
        self._parse_memo_key: Optional[tuple[Any, ...]] = None
        # Parse diagnostics (also read by the memo key derivation —
        # must exist before the first parse).
        self._last_parsed_attribute: Optional[str] = None
        self._last_parsed_count: int = 0
        self._last_parsed_gap_seconds: Optional[float] = None
        # #359 (RienduPre's derivative-entity setup): one-shot WARNING
        # when the configured entity is readable but exposes no price
        # array — percentile classification silently degrades to NORMAL
        # and only the classifier_path attribute hints at why.
        self._no_price_array_warned = False
        # Cached percentile breakpoints, recomputed when the price
        # cache or the rolling window's slot changes.
        # Keys: ``p10``, ``p25``, ``p75``, ``p90`` (floats, for the
        # diagnostic path string) plus ``values`` — the sorted window
        # itself, which is what the classifier actually buckets against
        # (#728).
        self._percentile_breaks: Optional[Dict[str, Any]] = None
        self._percentile_breaks_for: Optional[str] = None  # window key
        # #728 (Azlinon's weekend test): fixed Time-of-Use plans are
        # classified by their distinct rate values, not by the rolling
        # window. The ledger remembers each rounded price and the newest
        # slot that carried it, so a flat weekend still knows 0.10 is
        # the plan's cheap tier even when the cache holds nothing else.
        # Entries unseen for 7 days age out (plan changes).
        self._tier_ledger: Dict[float, datetime] = {}
        self._tier_memo: Optional[List[float]] = None
        self._tier_memo_for: Optional[tuple[Any, ...]] = None
        # #728: a level, once displayed for a past slot, is never
        # rewritten — re-ranking the past at read time made Friday's
        # honest very_expensive read "normal" on Saturday. Keyed by
        # slot timestamp, pruned past 48 h.
        self._level_history: Dict[datetime, Optional[PriceLevel]] = {}
        # #359 follow-up — surface which classifier path produced the most
        # recent ``price_level`` via the ``tariff_classifier_path`` sensor
        # attribute. Lets users see WHY their classification is what it
        # is (especially the cold-start / no-prices_today fallback paths
        # that produce NORMAL silently).
        self._last_classifier_path: str = "unknown"
        #: (#994) which absence the last curve read ran into, if any.
        self._last_curve_absence: str = LEVEL_NO_PRICES
        #: (#994) where the last current-price read came from.
        self._last_price_source: str = "fallback"
        #: (#994) per-slot absence, frozen beside ``_level_history``.
        self._absence_history: Dict[datetime, Optional[str]] = {}

    # Day-ahead curves don't change once published; re-fetch only to
    # pick up tomorrow's prices when they publish (~13:00 CET).
    SERVICE_PRICE_REFRESH = timedelta(minutes=30)
    # After a failed fetch (API outage, integration starting), don't
    # retry every cycle — wait this long (#485 F6).
    SERVICE_PRICE_RETRY = timedelta(minutes=5)

    async def async_refresh_service_prices(self) -> bool:
        """Fetch the day-ahead curve from the official Nord Pool core
        integration's ``get_prices_for_date`` action.

        The official integration (HA 2024.12+) exposes no price arrays
        as sensor attributes (core#132856) — unlike the HACS custom
        component's ``raw_today`` — so the curve has to be pulled via a
        service call. Must run on the event loop; the coordinator calls
        it once per update cycle and this method throttles itself.

        Returns True when fresh prices were stored.
        """
        # #518: when the user configured their own price entity that ISN'T a
        # Nord Pool sensor (e.g. a Tibber sensor with VAT/fees), do NOT pull
        # the Nord Pool day-ahead curve even if that integration is
        # installed. Mixing a custom current price with a Nord Pool curve
        # gave different prices AND percentile levels, and relabelled the
        # provider "nordpool_official" (RienduPre). The custom entity (+ its
        # forecast attribute / dynamic_forecast_entity) is the single source.
        # A user who configured the official Nord Pool ``nord_pool_*`` sensor
        # DOES need this fetch (that sensor exposes no curve), so it's kept.
        if self._user_configured_price and not (
            self._price_entity and "nord_pool" in self._price_entity
        ):
            return False
        services = getattr(self.hass, "services", None)
        if services is None or not services.has_service(
            "nordpool", "get_prices_for_date",
        ):
            return False

        now = dt_util.now()
        if (
            self._service_prices
            and self._service_prices_fetched_at is not None
            and now - self._service_prices_fetched_at < self.SERVICE_PRICE_REFRESH
        ):
            return False

        # Failure backoff (#485 F6): a fetch that yielded nothing
        # timestamps the attempt too, so an outage costs one retry per
        # SERVICE_PRICE_RETRY instead of two blocking service calls
        # every coordinator cycle.
        if (
            self._service_prices_failed_at is not None
            and now - self._service_prices_failed_at < self.SERVICE_PRICE_RETRY
        ):
            return False

        entries = self.hass.config_entries.async_entries("nordpool")
        if not entries:
            return False
        entry_id = entries[0].entry_id

        points: List[PricePoint] = []
        for day in (now.date(), now.date() + timedelta(days=1)):
            try:
                resp = await services.async_call(
                    "nordpool",
                    "get_prices_for_date",
                    {"config_entry": entry_id, "date": day.isoformat()},
                    blocking=True,
                    return_response=True,
                )
            except Exception as err:  # noqa: BLE001 — tomorrow not yet published, network, …
                _LOGGER.debug(
                    "Nord Pool get_prices_for_date(%s) failed: %s", day, err,
                )
                continue
            if not isinstance(resp, dict):
                continue
            # Response is keyed by area: {"CH": [{start, end, price}, …]}.
            # SEM is a single-home integration — use the first area.
            for area_prices in resp.values():
                if isinstance(area_prices, list):
                    for item in area_prices:
                        if not isinstance(item, dict):
                            continue
                        ts = item.get("start")
                        price = item.get("price")
                        if ts is None or price is None:
                            continue
                        try:
                            dt = (
                                datetime.fromisoformat(ts)
                                if isinstance(ts, str) else ts
                            )
                            points.append(PricePoint(
                                timestamp=dt,
                                # The action returns raw spot in
                                # currency/MWh ("All prices are returned
                                # in [Currency]/MWh" — integration docs);
                                # SEM works in currency/kWh.
                                price=float(price) / 1000.0,
                                currency=self.currency,
                            ))
                        except (ValueError, TypeError):
                            continue
                break

        if not points:
            self._service_prices_failed_at = now
            return False
        self._service_prices = sorted(points, key=lambda p: p.timestamp)
        self._service_prices_fetched_at = now
        self._service_prices_failed_at = None
        if self._provider_name == "unknown":
            self._provider_name = "nordpool_official"
        _LOGGER.debug(
            "Nord Pool service fetch: %d price points (%s … %s)",
            len(self._service_prices),
            self._service_prices[0].timestamp.isoformat(),
            self._service_prices[-1].timestamp.isoformat(),
        )
        return True

    @staticmethod
    def is_price_entity_candidate(entity_id: str) -> bool:
        """Whether an entity id looks like a dynamic-tariff price sensor.

        Shared by runtime provider detection and the options-flow
        auto-fill (#485 K5) — the two lists had drifted: the flow
        missed Octopus and Amber despite its own dropdown label
        promising them, while knowing the official Nord Pool shape the
        runtime had just learned. Keep this in sync with the provider
        branches in ``detect_provider``. ENTSO-e is the exception: it is
        found by registry platform, from two of its sensors, so the flow
        leaves the field empty for it (``entsoe_entity_ids``, #1051).
        """
        eid = entity_id.lower()
        if "nord_pool" in eid and eid.endswith("_current_price"):
            return True  # official Nord Pool core integration
        if "electricity_price" in eid:
            return True  # Tibber
        if "amber" in eid and "general_price" in eid:
            return True
        if "octopus_energy" in eid and "current_rate" in eid:
            return True
        return any(p in eid for p in ("nordpool", "awattar"))

    @staticmethod
    def _entsoe_registry_rows(hass: HomeAssistant) -> list[Any]:
        """ENTSO-e's enabled sensors in the entity registry. Empty when the
        registry cannot be read (a mocked hass, or one still starting)."""
        try:
            from homeassistant.helpers import entity_registry as er
            entries = list(er.async_get(hass).entities.values())
        except Exception:  # noqa: BLE001 — no registry, no ENTSO-e
            return []
        return [e for e in entries
                if getattr(e, "platform", None) == ENTSOE_PLATFORM
                and getattr(e, "domain", None) == "sensor"
                and getattr(e, "disabled_by", None) is None]

    @staticmethod
    def entsoe_entity_ids(hass: HomeAssistant) -> set[str]:
        """(#1051) Every ENTSO-e sensor, for the options-flow auto-fill to
        pass over. Its average sensor's id contains ``electricity_price``,
        which the Tibber pattern above matches, and saving it as the price
        entity would make the day's average read as the price now."""
        return {e.entity_id
                for e in DynamicTariffProvider._entsoe_registry_rows(hass)}

    def _detect_entsoe(self) -> Optional[str]:
        """(#1051) ENTSO-e: the price now from its ``current_price`` sensor,
        the curve from the sensor of the same setup that carries ``prices``.

        Both must be there. Without a curve the integration has not
        published yet, and the next read tries again — ``_price_entity``
        stays empty, so ``_read_current_price_value`` asks once more. A
        sensor set to report per MWh is refused: SEM reads currency per kWh,
        and a price a thousand times too high would classify and cost as
        such.
        """
        by_setup: Dict[str, list[Any]] = {}
        for row in self._entsoe_registry_rows(self.hass):
            by_setup.setdefault(str(row.config_entry_id or ""), []).append(row)
        for _setup, rows in sorted(by_setup.items()):
            rows = sorted(rows, key=lambda r: r.entity_id)
            current = next(
                (r for r in rows
                 if str(r.unique_id).endswith(ENTSOE_CURRENT_PRICE_KEY)),
                None,
            )
            if current is None:
                continue
            curve = None
            # The current-price sensor first: an integration version that
            # puts the arrays on it needs no second entity.
            for row in [current] + [r for r in rows if r is not current]:
                state = self.hass.states.get(row.entity_id)
                if state is not None and isinstance(
                    state.attributes.get("prices"), list,
                ):
                    curve = row.entity_id
                    break
            if curve is None:
                continue
            state = self.hass.states.get(current.entity_id)
            unit = str(
                (state.attributes.get("unit_of_measurement") if state else None)
                or current.unit_of_measurement or ""
            )
            if unit.lower().endswith("/mwh"):
                if not getattr(self, "_entsoe_mwh_warned", False):
                    self._entsoe_mwh_warned = True
                    _LOGGER.warning(
                        "ENTSO-e prices are per MWh (%s, %s); SEM reads them "
                        "per kWh. Set the ENTSO-e energy scale to kWh, or "
                        "choose a price entity in kWh.",
                        current.entity_id, unit,
                    )
                continue
            self._price_entity = current.entity_id
            self._forecast_entity = (
                curve if curve != current.entity_id else None
            )
            self._provider_name = "entsoe"
            _LOGGER.info(
                "Detected ENTSO-e: price now from %s, day-ahead curve from %s",
                current.entity_id, curve,
            )
            return "entsoe"
        return None

    def detect_provider(self) -> Optional[str]:
        """Auto-detect available price integration."""
        # #518: a user-configured price entity (``dynamic_tariff_entity``) is
        # authoritative — keep "custom" even when it momentarily reads
        # unavailable/unknown. The previous code fell THROUGH to the
        # auto-detect scan below on a transient blip, so a brief Tibber
        # outage silently swapped the provider to "nordpool_official" (a
        # different source with different prices/levels) — RienduPre's
        # "schemas/prices/levels are very different" symptom. The cached
        # curve / fallback price covers the gap; the source must not change.
        if self._user_configured_price:
            self._provider_name = "custom"
            return "custom"

        if self._price_entity:
            state = self.hass.states.get(self._price_entity)
            if state and state.state not in ("unknown", "unavailable"):
                self._provider_name = "custom"
                return "custom"

        # Try Tibber
        for state in self.hass.states.async_all("sensor"):
            entity_id = state.entity_id
            if "electricity_price" in entity_id and "tibber" in (
                state.attributes.get("integration", "")
            ):
                self._price_entity = entity_id
                self._provider_name = "tibber"
                _LOGGER.info("Detected Tibber price entity: %s", entity_id)
                return "tibber"

        # Try Amber Electric (Australia)
        for state in self.hass.states.async_all("sensor"):
            entity_id = state.entity_id
            if "amber" in entity_id and "general_price" in entity_id:
                self._price_entity = entity_id
                self._provider_name = "amber"
                # Try to find the forecast entity for price forecasts
                forecast_id = entity_id.replace("general_price", "general_forecast")
                forecast_state = self.hass.states.get(forecast_id)
                if forecast_state and forecast_state.state not in ("unknown", "unavailable"):
                    self._forecast_entity = forecast_id
                # Try to find the feed-in price entity for dynamic export rate
                feedin_id = entity_id.replace("general_price", "feed_in_price")
                feedin_state = self.hass.states.get(feedin_id)
                if feedin_state and feedin_state.state not in ("unknown", "unavailable"):
                    self._feedin_entity = feedin_id
                _LOGGER.info("Detected Amber Electric price entity: %s", entity_id)
                return "amber"

        # Try Octopus Energy (UK)
        for state in self.hass.states.async_all("sensor"):
            entity_id = state.entity_id
            if "octopus_energy" in entity_id and "current_rate" in entity_id:
                self._price_entity = entity_id
                self._provider_name = "octopus"
                # Discover event entities for today/tomorrow rate arrays
                base = entity_id.replace("sensor.", "event.").replace("_current_rate", "")
                for suffix in ("_current_day_rates", "_next_day_rates"):
                    event_id = base + suffix
                    event_state = self.hass.states.get(event_id)
                    if event_state and event_state.state not in ("unknown", "unavailable"):
                        self._forecast_entity = event_id
                        break
                # Try export rate sensor
                export_id = entity_id.replace("current_rate", "export_current_rate")
                export_state = self.hass.states.get(export_id)
                if export_state and export_state.state not in ("unknown", "unavailable"):
                    self._feedin_entity = export_id
                _LOGGER.info("Detected Octopus Energy price entity: %s", entity_id)
                return "octopus"

        # Try the official Nord Pool core integration (HA 2024.12+).
        # It exposes no price arrays as attributes (core#132856) — the
        # curve comes from the nordpool.get_prices_for_date action via
        # async_refresh_service_prices. Entity ids look like
        # sensor.nord_pool_<area>_current_price.
        for state in self.hass.states.async_all("sensor"):
            entity_id = state.entity_id
            if "nord_pool" in entity_id and entity_id.endswith("_current_price"):
                self._price_entity = entity_id
                self._provider_name = "nordpool_official"
                _LOGGER.info(
                    "Detected official Nord Pool price entity: %s "
                    "(day-ahead curve via get_prices_for_date action)",
                    entity_id,
                )
                return "nordpool_official"

        # Try Nordpool (HACS custom component — attribute arrays)
        for state in self.hass.states.async_all("sensor"):
            entity_id = state.entity_id
            if "nordpool" in entity_id:
                self._price_entity = entity_id
                self._provider_name = "nordpool"
                _LOGGER.info("Detected Nordpool price entity: %s", entity_id)
                return "nordpool"

        # Try aWATTar
        state = self.hass.states.get("sensor.awattar")
        if state and state.state not in ("unknown", "unavailable"):
            self._price_entity = "sensor.awattar"
            self._provider_name = "awattar"
            _LOGGER.info("Detected aWATTar price entity")
            return "awattar"

        # ENTSO-e last (#1051): an install that already found its prices
        # above keeps them.
        return self._detect_entsoe()

    def _read_current_price(self) -> float:
        """The current price. See ``_read_current_price_with_source``."""
        return self._read_current_price_with_source()[0]

    def _read_current_price_with_source(self) -> Tuple[float, str]:
        """The current price and WHERE it came from: ``entity``, ``cache``
        or ``fallback``.

        (#994) The last of the three is a configured constant, default
        0.30, invented for a provider that could not read anything. In
        percentile mode that never mattered — an empty cache had already
        refused. In ``static`` classification mode it did: the fixed CHF
        cutoffs classified the constant and published a confident level
        for an install whose price entity was dead.
        """
        price = self._read_current_price_value()
        return price, self._last_price_source

    def _read_current_price_value(self) -> float:
        """Read current price from the price entity.

        Fallback chain when the entity can't be read:
        1. cached day-ahead slot covering "now" (entity flaps,
           core#166742)
        2. average of the cached curve (slot lookup missed — e.g. the
           cache only holds yesterday after a long outage)
        3. ``fallback_price`` (configurable; defaults to 0.30)
        """
        self._last_price_source = "fallback"
        if not self._price_entity:
            self.detect_provider()
        if not self._price_entity:
            return self._fallback_import_rate()

        state = self.hass.states.get(self._price_entity)
        if state and state.state not in ("unknown", "unavailable"):
            try:
                value = finite_float(state.state)
                # (#994) NaN and inf parse perfectly well and then compare
                # False against every threshold, so a price of "nan" would
                # have been classified rather than refused.
                if math.isfinite(value):
                    self._last_price_source = "entity"
                    return value
            except (ValueError, TypeError):
                pass

        # Entity temporarily unavailable: prefer the cached price curve
        # over the configured fallback. HA core's Tibber integration has
        # been flapping to ``unavailable`` between polls since the
        # 2026.1 OAuth2 migration (core#166742) — a constant here
        # would silently distort cost accumulation and classification
        # for most of every poll cycle, while the day-ahead curve in
        # the cache is still perfectly valid.
        cached = self._cached_price_for(dt_util.now())
        if cached is not None:
            self._last_price_source = "cache"
            return cached
        return self._fallback_import_rate()

    def current_rate_is_read(self, side: str) -> bool:
        """(#1487) False while the rate is a stand-in: the import price when
        neither the price entity nor a stored slot for this hour could be
        read (``_last_price_source``), the export price when a feed-in
        entity is set and cannot be read. A stored slot is the real price
        of this hour; a fixed export rate is the user's own."""
        if side == "export":
            feedin = getattr(self, "_feedin_entity", None)
            if not feedin:
                return True
            state = self.hass.states.get(feedin)
            if not state or state.state in ("unknown", "unavailable"):
                return False
            try:
                return math.isfinite(finite_float(state.state))
            except (ValueError, TypeError):
                return False
        return getattr(self, "_last_price_source", "fallback") != "fallback"

    def _fallback_import_rate(self) -> float:
        """Best price guess without entity state or a current slot.

        A guess, and labelled one: the caller's ``_last_price_source`` stays
        ``fallback`` even when the cache supplies an average, because an
        average of yesterday is not this hour's price.
        """
        if self._prices_cache:
            vals = [p.price for p in self._prices_cache if p.price is not None]
            if vals:
                return sum(vals) / len(vals)
        return self.fallback_price

    def _cached_price_for(self, when: datetime) -> Optional[float]:
        """Price of the cached slot covering ``when``, if any."""
        cache = self._prices_cache
        if not cache:
            return None
        interval = self._detect_interval(cache)
        for p in cache:
            try:
                if p.timestamp <= when < p.timestamp + interval:
                    return p.price
            except TypeError:
                # naive/aware mismatch between cache and clock — treat
                # as a cache miss rather than blowing up the update loop
                return None
        return None

    @staticmethod
    def _curve_memo_key(state: State | None, fc_state: State | None, interval_s: float, *extra: datetime | None) -> tuple[Any, ...]:
        """When a parsed price curve may be reused — ONE rule for the import
        and the feed-in curve (#1162).

        HA State objects are immutable — a new object (new id +
        last_updated) appears on every entity update, so identity +
        last_updated is a free change detector. The trailing slot epoch
        expires the memo every market slot anyway: an entity that stays
        silent across midnight keeps its State object, and a flat "today"
        array is anchored to the CURRENT day, so it must be re-read.
        """
        return (
            id(state),
            getattr(state, "last_updated", None),
            id(fc_state),
            getattr(fc_state, "last_updated", None),
            *extra,
            int(dt_util.now().timestamp() // interval_s),
        )

    def _read_prices_list(self) -> List[PricePoint]:
        """Read upcoming prices from entity attributes.

        Supports a range of provider attribute shapes:

        * **Tibber HA core**: ``today`` / ``tomorrow`` array of dicts
          with ``startsAt`` + ``total`` (full price incl. tax)
        * **Tibber API v2 / Tibber Pulse 15-min** (PROD: RienduPre,
          Discussion #432, 2026-06-07): same shape but 96 entries
          (15-min granularity).
        * **Nordpool**: ``raw_today`` / ``raw_tomorrow`` with
          ``start`` + ``value`` (raw spot, no taxes).
        * **EnergyZero NL** / **EasyEnergy NL**: ``prices_today``
          / ``prices_tomorrow`` with ``start`` + ``price`` (15-min
          shape on some installs).
        * **ENTSO-E** (15-min PROD use in NL/DE): often
          ``prices`` array with ``time`` + ``price``.
        * **Amber Electric** / **Octopus Energy**: ``forecasts`` /
          ``rates`` with ``start_time`` + ``per_kwh``.
        * **Energy Hub Poland** (#1562): ``today_prices`` /
          ``tomorrow_prices``, a map of hour (0–23) to price. Every
          day-keyed name reads that map shape too.
        * **Tibber Grid Reward** (HACS, #491 — covers Tibber Pulse
          accounts where the core integration provisions no
          ``electricity_price`` forecast sensor, upstream
          core#153312): ``today_raw`` / ``tomorrow_raw`` with
          ``time`` + ``price`` (its ``today`` / ``tomorrow`` are
          comma-joined *strings*, skipped by the list guard). The
          entity id (``sensor.current_price``) is too generic to
          auto-detect — users configure it via
          ``dynamic_tariff_entity``.

        v1.7.2-beta.3 (2026-06-07): also tries ``prices`` (singular)
        + ``time`` / ``hour`` timestamp keys after seeing them in
        community-shared NL 15-min sensor templates. The diagnose
        surface exposes which attribute matched so an empty result
        for a non-listed shape is visible without a maintainer
        having to read the raw entity dump.

        v1.7.6 (#732): the day-keyed attributes above also accept a
        **flat numeric list** — ``today: [0.25, 0.30, …]`` — not just a
        list of dicts. This is Nordpool's *own* ``today`` / ``tomorrow``
        shape and the one most template/derivative sensors copy; the
        index is the slot counted from the day's local midnight, the
        granularity (hourly / 30-min / 15-min) is read from the list
        length, and ``None`` gap padding is skipped without shifting the
        remaining slots. A bare ``prices`` list has no day reference, so
        the flat shape is accepted only for the ``today`` / ``tomorrow``
        keys (see ``_flat_list_base``).
        """
        state: Any
        state = (
            self.hass.states.get(self._price_entity)
            if self._price_entity else None
        )
        if state is None and not self._service_prices:
            return []

        # #485 F7: memo check. HA State objects are immutable — a new
        # object (new id + last_updated) appears on every entity update,
        # so identity + last_updated is a free change detector. The slot
        # epoch invalidates when the percentile window's slot rolls over
        # (cached PricePoint.level values are classified against that
        # window). A hit skips the full parse AND keeps the diag fields
        # from the last real parse.
        fc_state: Any
        fc_state = (
            self.hass.states.get(self._forecast_entity)
            if self._forecast_entity else None
        )
        memo_interval_s = getattr(self, "_last_parsed_gap_seconds", None) or 3600.0
        memo_key = self._curve_memo_key(
            state, fc_state, memo_interval_s,
            self._service_prices_fetched_at,
        )
        if (
            memo_key == getattr(self, "_parse_memo_key", None)
            and getattr(self, "_parse_memo", None) is not None
        ):
            return cast("List[PricePoint]", self._parse_memo)

        # v1.7.2-beta.3: clear the per-cycle diag fields so the
        # diagnose surface reflects THIS read, not the prior one.
        self._last_parsed_attribute = None
        self._last_parsed_count = 0
        self._last_parsed_gap_seconds = None

        prices: list[Any]
        prices = []
        # (#994) Attributes hanging off an UNREADABLE entity are the last
        # thing it said, not what it says now. The flap guard below exists
        # to keep a cache we already parsed while the entity blinks
        # (core#166742) — it never meant "parse a new curve out of an
        # entity that will not read". Doing so made the two accessors
        # answer differently for the same instant, and made the answer
        # depend on which of them ran first in a cycle: a curve read
        # populated the cache, and the next current-price read then found
        # a "cached" slot and classified confidently what it had just
        # refused. Same rule as #991: an entity that has not loaded is not
        # an entity reporting a price.
        _readable = bool(state) and state.state not in ("unknown", "unavailable")
        attrs = state.attributes if (state and _readable) else {}

        # Tibber + NL EnergyZero/EasyEnergy + Tibber Grid Reward +
        # Nordpool raw_* + generic. Each item may be a ``{start, value}``
        # -style dict OR a bare number: Nordpool's own ``today`` /
        # ``tomorrow`` attributes (and the template/derivative sensors
        # that mirror them, #732) expose a flat float list indexed from
        # the day's local midnight. Both shapes are parsed here so a
        # recognised attribute NAME is never rejected for its element
        # SHAPE — the exact failure #732 reported (the name was listed in
        # the warning, the flat array was silently dropped anyway).
        # (#1051) The forecast entity's arrays count too, read only when the
        # price entity yields none: ENTSO-e keeps its day-ahead curve on a
        # sibling of the sensor that holds the price now. The #994 rule
        # above holds for that entity as well.
        _fc_readable = (
            bool(fc_state) and fc_state.state not in ("unknown", "unavailable")
        )
        for day_attrs in (attrs, fc_state.attributes if _fc_readable else {}):
            if prices:
                break
            pairs, key = _parse_day_keyed(day_attrs)
            for dt, val in pairs:
                prices.append(PricePoint(
                    timestamp=dt,
                    price=val,
                    currency=self.currency,
                    level=self._classify_price(val),
                ))
            if prices and not self._last_parsed_attribute:
                self._last_parsed_attribute = key

        # Generic forecast: "forecasts" or "rates" attribute (Amber Electric,
        # Octopus Energy, or any provider that stores an array of price dicts).
        # Checks the price entity first, then the dedicated forecast entity if set.
        if not prices:
            forecast_sources = [attrs]
            if self._forecast_entity:
                fc_state = self.hass.states.get(self._forecast_entity)
                if fc_state:
                    forecast_sources.append(fc_state.attributes)
            for src_attrs in forecast_sources:
                pairs, attr_key = _parse_forecast_list(src_attrs)
                for dt, val in pairs:
                    prices.append(PricePoint(
                        timestamp=dt,
                        price=val,
                        currency=self.currency,
                        level=self._classify_price(val),
                    ))
                if prices and not self._last_parsed_attribute:
                    self._last_parsed_attribute = attr_key
                if prices:
                    break  # Found data in this source, stop

        # Official Nord Pool core integration: the curve was fetched via
        # the get_prices_for_date action (async_refresh_service_prices,
        # driven by the coordinator) — there are no attribute arrays to
        # parse (core#132856). Attribute shapes win when both exist.
        if not prices and self._service_prices:
            for sp in self._service_prices:
                prices.append(PricePoint(
                    timestamp=sp.timestamp,
                    price=sp.price,
                    currency=self.currency,
                    level=self._classify_price(sp.price),
                ))
            self._last_parsed_attribute = "service:nordpool.get_prices_for_date"

        # Mixed naive/aware timestamps (e.g. a template sensor emitting
        # naive ISO strings alongside an aware provider array) would make
        # the sort below raise TypeError. Tag naive entries with HA's
        # local tz; all-naive arrays (legacy tests / custom clocks) pass
        # through untouched.
        if any(p.timestamp.tzinfo is not None for p in prices) and any(
            p.timestamp.tzinfo is None for p in prices
        ):
            for p in prices:
                if p.timestamp.tzinfo is None:
                    p.timestamp = p.timestamp.replace(
                        tzinfo=dt_util.DEFAULT_TIME_ZONE,
                    )

        prices = sorted(prices, key=lambda p: p.timestamp)

        # Dedupe identical timestamps (keep first): entities that expose
        # the same curve under two recognised attribute names (e.g.
        # ``prices`` plus ``prices_today``, or Tibber ``today`` next to
        # Nordpool-style ``raw_today``) would otherwise double every
        # point and skew the percentile breaks and today's avg.
        if prices:
            seen: set[str] = set()
            deduped: List[PricePoint] = []
            for p in prices:
                if p.timestamp in seen:
                    continue
                seen.add(p.timestamp)
                deduped.append(p)
            prices = deduped

        # v1.7.2-beta.3: record diagnostic info about the parse for
        # the tariff diagnose surface. Tells users (and us) which
        # attribute matched + the detected sample interval so a
        # 15-min vs hourly mismatch shows up cleanly.
        self._last_parsed_count = len(prices)
        if len(prices) >= 2:
            gap = (prices[1].timestamp - prices[0].timestamp).total_seconds()
            self._last_parsed_gap_seconds = gap if 0 < gap <= 3600 else None

        # #359 derivative-entity diagnostic: a template/derivative sensor
        # that only mirrors the current price (no array attributes) makes
        # percentile classification silently degrade to NORMAL-only and
        # disables cheap-window planning. Surface it once, actionably,
        # instead of leaving the hint buried in classifier_path.
        if prices:
            self._no_price_array_warned = False  # recovered
        elif (
            state is not None
            and state.state not in ("unknown", "unavailable")
            and not self._no_price_array_warned
        ):
            self._no_price_array_warned = True
            # (#1562) the names come from the parser's own list, so the
            # message cannot leave out one it reads (class 24)
            _LOGGER.warning(
                "Tariff entity %s has a readable state but exposes no "
                "recognised price-array attribute (%s / forecasts / "
                "rates). Each must hold a list of {start, value} "
                "entries, a flat list of numbers (one per hourly/30-min/"
                "15-min slot from local midnight, #732) or a map of hour "
                "(0-23) to price (#1562). "
                "Percentile classification and cheap-window planning are "
                "degraded (#359). If this is a derivative/template sensor, "
                "pass the provider's array through (attributes: "
                "prices_today: \"{{ state_attr('sensor.<provider>', "
                "'prices_today') }}\") or point SEM at the provider's "
                "native sensor.",
                self._price_entity, " / ".join(DAY_KEYED_PRICE_ATTRS),
            )

        # Entity flap guard (HA core#166742: Tibber reads ``unavailable``
        # between polls since the 2026.1 OAuth2 migration, dropping its
        # attributes): an empty parse from an *unavailable* entity must
        # not wipe a previously good cache. Day-ahead prices don't go
        # stale within a poll cycle, and wiping would break percentile
        # classification, the cheap windows and the schedule card until
        # the next successful poll. An *available* entity with no
        # recognised shape still yields [] so the diagnose surface
        # reflects the truth.
        if (
            not prices
            and self._prices_cache
            and (state is None or state.state in ("unknown", "unavailable"))
        ):
            self._parse_memo = self._prices_cache
            self._parse_memo_key = memo_key
            return self._prices_cache

        # #359: write back to the cache so ``_get_percentile_breaks``
        # can compute today's distribution. The classification done
        # in-line above used the cold cache (static fallback); now
        # reclassify with percentile breaks if there's enough data.
        # Single pass — cheap relative to the dozens of HA-state
        # reads above. The window key inside ``_get_percentile_breaks``
        # keeps the calculation to once per slot / cache change.
        self._prices_cache = prices
        self._percentile_breaks = None  # invalidate to force recompute
        self._percentile_breaks_for = None
        self._tier_memo_for = None  # cache changed — re-detect tiers (#728)
        if prices:
            # (#994) Every mode, not just percentile. In fixed-cutoff mode
            # the per-slot levels were left as the inline parse-time guess
            # and ``_apply_levels`` never ran, so ``get_price_level_at``
            # answered a confident word for an hour ``get_price_level``
            # had already declined — the two-accessor disagreement this
            # issue exists to end, surviving in the one mode nobody looked
            # at. The static path keeps its levels either way; what changes
            # is that they now come from the same classifier, carrying the
            # same absence when there is one.
            self._apply_levels(prices)

        # Re-key the memo with the real detected gap (the provisional
        # key used the previous parse's gap — a first parse on a 15-min
        # market would otherwise hold a too-coarse hourly slot epoch).
        if self._last_parsed_gap_seconds and (
            self._last_parsed_gap_seconds != memo_interval_s
        ):
            memo_key = memo_key[:-1] + (
                int(dt_util.now().timestamp() // self._last_parsed_gap_seconds),
            )
        self._parse_memo = prices
        self._parse_memo_key = memo_key

        return prices

    def _classify_price(self, price: float) -> PriceLevel:
        """The level alone — see ``_classify_price_with_path``."""
        return self._classify_price_with_path(price)[0]

    def _classify_price_with_path(
        self, price: float,
    ) -> Tuple[PriceLevel, str]:
        """Classify a price into levels, and say which path produced it.

        (#994) The path used to reach callers only as the
        ``_last_classifier_path`` SIDE-EFFECT, and every caller that
        wanted it read the attribute some time after the call — by which
        point another classification could have overwritten it. Caught on
        the .175 rig: the sensor published ``normal`` beside
        ``classifier_path: negative_price_shortcircuit`` on a positive
        price, because ``_apply_levels`` had classified the curve's one
        negative slot last. Returning the pair makes a level and its
        reason one answer; the attribute stays for the #359 diagnostic.

        v1.7.0 / #359: when ``classification_mode == "percentile"``,
        bucket relative to a rolling ~24h price distribution (the slot
        in progress + the next 24h, padded backwards while tomorrow's
        prices aren't published yet — see ``_get_percentile_breaks``):

        - ``very_cheap`` — bottom 10%
        - ``cheap``      — bottom 25%
        - ``normal``     — 25 – 75%
        - ``expensive``  — top 25%
        - ``very_expensive`` — top 90%+

        That works on Tibber / Octopus / Amber / Nordpool where the
        absolute price range varies daily and the static 0.15 / 0.35
        CHF cutoffs flag everything as ``normal`` (UK summer) or
        ``very_expensive`` (winter peaks).

        ``static`` preserves the legacy fixed-cutoff behaviour for
        users with flat tariffs or unpredictable spike markets.

        #359 follow-up (beta.16): when the user picked ``percentile``
        but the breaks can't be computed (cold start, < 4 points, flat
        day), DO NOT silently fall through to the static cutoffs.
        Those thresholds are calibrated for CHF (0.15 / 0.35) and
        silently mis-classify any other currency — RienduPre's
        Tibber NL install reported €0.30 as ``normal`` for this exact
        reason. Return ``NORMAL`` instead: a neutral default that
        doesn't trigger cheap-window or expensive-window automation
        until we actually have data to classify against.
        """
        if price < 0:
            self._last_classifier_path = "negative_price_shortcircuit"
            return PriceLevel.NEGATIVE, self._last_classifier_path

        if self.classification_mode == "percentile":
            # #728 second round: a fixed-tier plan's cheap/normal/
            # expensive are STRUCTURAL — the plan's 2–5 named rates —
            # not relative to the last 24 h. The rolling window leaks
            # exactly where @Azlinon predicted: a flat weekend floods
            # it (0.15 outranks into expensive at Friday's publish, the
            # genuine 0.30 peak collapses into the flat-day guard, and
            # 55 steady hours converge to all-NORMAL). When the curve
            # is a small set of repeating discrete values — detected,
            # not configured — classify by distinct value tier instead:
            # stable across any window and any publish event.
            tiers = self._discrete_tiers()
            if tiers is not None:
                level = self._tier_level(tiers, price)
                self._last_classifier_path = "tou_tiers(" + ",".join(
                    f"{t:g}:{self._tier_level(tiers, t).value}"
                    for t in tiers
                ) + ")"
                return level, self._last_classifier_path
            breaks = self._get_percentile_breaks()
            if breaks is not None:
                # _get_percentile_breaks sets the active-path string in
                # the happy case; just return the bucketed level.
                #
                # #728: compare POSITIONS in the sorted window, not
                # prices. A nearest-rank quantile lands on an actual
                # sample, so on a discrete Time-of-Use plan p75 IS one
                # of the three tier prices — and ``price >= p75`` then
                # swallowed that entire tier. Half of @Azlinon's day
                # read as EXPENSIVE and NORMAL was unreachable.
                #
                # In index space each hour keeps its own slot and a
                # tier sits at its middle. Where a price occurs at most
                # once the two comparisons are equivalent, so #359's
                # continuous curves are untouched.
                window = breaks["values"]
                n = len(window)
                pos = self._window_position(window, price)
                path = self._last_classifier_path
                if pos <= _quantile_index(n, 0.10):
                    return PriceLevel.VERY_CHEAP, path
                if pos <= _quantile_index(n, 0.25):
                    return PriceLevel.CHEAP, path
                if pos >= _quantile_index(n, 0.90):
                    return PriceLevel.VERY_EXPENSIVE, path
                if pos >= _quantile_index(n, 0.75):
                    return PriceLevel.EXPENSIVE, path
                return PriceLevel.NORMAL, path
            # #359: percentile requested but no breaks available.
            # Return NORMAL as a safe default. NEVER apply the
            # CHF-calibrated static cutoffs here — they're wrong for
            # any non-CHF tariff and silently produce confusing
            # classifications that look like a SEM bug.
            # _last_classifier_path already set by _get_percentile_breaks
            # to one of the fallback_* values that explain why.
            _LOGGER.debug(
                "tariff/#359: percentile mode but no breaks (%s) — "
                "returning NORMAL (safe default).",
                self._last_classifier_path,
            )
            return PriceLevel.NORMAL, self._last_classifier_path

        # Static thresholds (legacy + explicit opt-in).
        # Only reached when classification_mode == "static" — the user
        # has explicitly chosen fixed cutoffs because their tariff is
        # flat or their CHF/EUR scale matches the defaults.
        self._last_classifier_path = "static_fixed_cutoffs"
        path = self._last_classifier_path
        if price < self.cheap_threshold * 0.5:
            return PriceLevel.VERY_CHEAP, path
        if price < self.cheap_threshold:
            return PriceLevel.CHEAP, path
        if price > self.expensive_threshold * 1.5:
            return PriceLevel.VERY_EXPENSIVE, path
        if price > self.expensive_threshold:
            return PriceLevel.EXPENSIVE, path
        return PriceLevel.NORMAL, path

    @staticmethod
    def _window_position(sorted_values: List[float], price: float) -> float:
        """Where ``price`` sits in the sorted window, in index space.

        A price the window carries once returns its index. A price it
        carries N times — every hour of a Time-of-Use tier posts the
        same number — returns the MIDDLE of the ranks it occupies,
        because the middle is where that tier sits in the day. A price
        absent from the window lands half-way between its neighbours.

        Bucketing on this instead of on the price itself is what fixes
        #728, and it is a narrow change: whenever a price occurs at
        most once, comparing indices and comparing values give the same
        answer, so every continuous curve (Nordpool, Tibber, Amber)
        keeps the boundaries #359 gave it. Only tied tiers move.
        """
        below = bisect_left(sorted_values, price)
        equal = bisect_right(sorted_values, price) - below
        return below + (equal - 1) / 2.0

    # #728: the plan's tier count maps onto the level scale center-out.
    # Two rates have no middle; the common 4-tier shape (super-off-peak /
    # off-peak / mid / peak) grows a deeper cheap end, not a second peak.
    _TIER_LEVELS: Dict[int, tuple[Any, ...]] = {
        2: (PriceLevel.CHEAP, PriceLevel.EXPENSIVE),
        3: (PriceLevel.CHEAP, PriceLevel.NORMAL, PriceLevel.EXPENSIVE),
        4: (PriceLevel.VERY_CHEAP, PriceLevel.CHEAP,
            PriceLevel.NORMAL, PriceLevel.EXPENSIVE),
        5: (PriceLevel.VERY_CHEAP, PriceLevel.CHEAP, PriceLevel.NORMAL,
            PriceLevel.EXPENSIVE, PriceLevel.VERY_EXPENSIVE),
    }

    def _tier_level(self, tiers: List[float], price: float) -> PriceLevel:
        """Map ``price`` onto its nearest tier's level."""
        levels = self._TIER_LEVELS[len(tiers)]
        idx = min(range(len(tiers)), key=lambda i: abs(tiers[i] - price))
        return cast("PriceLevel", levels[idx])

    def _discrete_tiers(self) -> Optional[List[float]]:
        """The plan's distinct rate values, when the tariff is a fixed
        Time-of-Use plan — else ``None`` and the percentile window runs.

        Detection, not configuration (#728): a ToU curve repeats a
        handful of values (24 hourly slots over 2–5 rates), a real
        market curve barely repeats at all. Discrete iff the ledger
        holds 2–5 distinct rounded values AND the current cache repeats
        its values ≥3× on average — RienduPre's Tibber day (17 distinct
        in 24 h, a few incidental repeats) stays percentile.

        The ledger outlives the cache so the flat weekend still knows
        the weekday tiers; entries unseen for 7 days age out. All
        timestamps involved come from the cache itself, so the ledger
        is wall-clock-free. Falls back to a ledger reset if a provider
        switches between naive and aware timestamps mid-flight.
        """
        cache = self._prices_cache
        if not cache:
            return None
        memo_key = (
            len(cache), cache[0].timestamp, cache[-1].timestamp,
        )
        if self._tier_memo_for == memo_key:
            return self._tier_memo

        valid = [
            (round(p.price, 4), p.timestamp)
            for p in cache if p.price is not None
        ]
        result: Optional[List[float]] = None
        if valid:
            try:
                for v, ts in valid:
                    prev = self._tier_ledger.get(v)
                    if prev is None or ts > prev:
                        self._tier_ledger[v] = ts
                newest = max(self._tier_ledger.values())
                cutoff = newest - timedelta(days=7)
                self._tier_ledger = {
                    v: ts for v, ts in self._tier_ledger.items()
                    if ts >= cutoff
                }
            except TypeError:
                # naive/aware mix across parses — start the ledger over
                # from the current cache.
                self._tier_ledger = {}
                for v, ts in valid:
                    prev = self._tier_ledger.get(v)
                    if prev is None or ts > prev:
                        self._tier_ledger[v] = ts
            distinct_now = {v for v, _ in valid}
            tiers = sorted(self._tier_ledger)
            if (
                2 <= len(tiers) <= 5
                and len(valid) >= 6
                and len(valid) / len(distinct_now) >= 3
            ):
                result = tiers

        self._tier_memo = result
        self._tier_memo_for = memo_key
        return result

    def _apply_levels(self, prices: List[PricePoint]) -> None:
        """Classify every cached point — but never rewrite the past.

        The old model re-ranked ALL points against the current window on
        every re-parse, so a morning that honestly displayed "expensive"
        re-read as "normal" once the flat weekend dominated the window
        (#728, @Azlinon's screenshots). A slot that is fully over keeps
        the last level it displayed while live; current and future slots
        reclassify freely. History is pruned past 48 h.
        """
        now = dt_util.now()
        interval = self._detect_interval(prices)

        def _c(ts: datetime) -> datetime:
            if ts.tzinfo is None and now.tzinfo is not None:
                return ts.replace(tzinfo=dt_util.DEFAULT_TIME_ZONE)
            if ts.tzinfo is not None and now.tzinfo is None:
                return _as_local(ts).replace(tzinfo=None)
            return ts

        for p in prices:
            ts = _c(p.timestamp)
            if ts + interval <= now and ts in self._level_history:
                p.level = self._level_history[ts]
                p.level_absence = self._absence_history.get(ts)
            else:
                lvl, path = self._classify_price_with_path(p.price)
                # (#994) The three percentile fallbacks resolved to a
                # confident NORMAL here, so ``get_price_level_at`` still
                # handed every consumer a word while ``get_price_level``
                # answered None for the very same hour. A slot with no
                # reference carries none.
                if path_has_no_reference(path):
                    p.level = None
                    # The reason THIS slot could not be classified, frozen
                    # with the slot, plus a curve-level copy for surfaces
                    # that ask once per day.
                    p.level_absence = absence_for_path(path)
                    self._last_curve_absence = p.level_absence
                else:
                    p.level = lvl
                    p.level_absence = None
                self._level_history[ts] = p.level
                self._absence_history[ts] = p.level_absence

        cutoff = now - timedelta(hours=48)
        for ts in [t for t in self._level_history if t < cutoff]:
            del self._level_history[ts]
            self._absence_history.pop(ts, None)

    def _get_percentile_breaks(self) -> Optional[Dict[str, Any]]:
        """Compute percentile breakpoints over a rolling ~24h window.
        Returns ``None`` when there's not enough data (< 4 points) for
        percentiles to be meaningful.

        The window is the slot in progress plus the next 24 hours; when
        less than 24h of future data is cached (tomorrow publishes
        ~13:00 CET), it extends backwards over the most recent past
        slots so it always covers roughly a day of context.

        Rationale: per-calendar-day breaks ignored
        tomorrow's published prices, so at 22:00 a price was bucketed
        against this morning's peak instead of the night ahead — the
        window that actually matters for cheap-window automation.

        Cached per slot (and invalidated whenever the price cache is
        re-parsed) so the calculation stays cheap.

        Side-effect: sets ``self._last_classifier_path`` to a string
        explaining which path was taken so users see WHY their
        classification ended up where it did (#359 follow-up — exposed
        via the ``tariff_classifier_path`` sensor attribute).
        """
        if not self._prices_cache:
            self._last_classifier_path = "percentile_fallback_cache_empty"
            return None

        now = dt_util.now()
        interval = self._detect_interval(self._prices_cache)

        # #359 follow-up: tz-coerce timestamps before comparing with the
        # local clock. Providers vary on what tz they emit — Tibber is
        # local, Nordpool is often UTC — and naive/aware mismatches
        # either crash the comparison or silently shift the window.
        def _coerce(ts: datetime) -> datetime:
            if ts.tzinfo is None and now.tzinfo is not None:
                return ts.replace(tzinfo=dt_util.DEFAULT_TIME_ZONE)
            if ts.tzinfo is not None and now.tzinfo is None:
                return _as_local(ts).replace(tzinfo=None)
            return ts

        try:
            slot_epoch = int(now.timestamp() // interval.total_seconds())
        except (OSError, OverflowError, ValueError):
            slot_epoch = 0
        window_key = f"{slot_epoch}|{len(self._prices_cache)}"
        if (
            self._percentile_breaks is not None
            and self._percentile_breaks_for == window_key
        ):
            # (#994) An early return used to leave the PREVIOUS caller's
            # path in place — the one string users read to learn why
            # their hour got its word. Re-state the cached one so the
            # attribute always belongs to the price just classified.
            self._last_classifier_path = str(
                self._percentile_breaks.get("path")
                or self._last_classifier_path)
            return self._percentile_breaks

        horizon = now + timedelta(hours=24)
        valid = [
            (p, _coerce(p.timestamp)) for p in self._prices_cache
            if p.price is not None
        ]
        future = [ts for _, ts in valid if now - interval < ts <= horizon]
        if future:
            future_span = max(timedelta(0), (max(future) + interval) - now)
        else:
            future_span = timedelta(0)
        # Pad backwards to ~24h of context when the future is short
        # (e.g. before tomorrow's prices publish, or late evening on a
        # today-only cache).
        lookback = max(timedelta(0), timedelta(hours=24) - future_span)
        window_start = now - interval - lookback

        window_prices = sorted(
            p.price for p, ts in valid
            if window_start < ts <= horizon
        )
        if len(window_prices) < 4:
            self._last_classifier_path = (
                f"percentile_fallback_too_few_prices(n={len(window_prices)})"
            )
            _LOGGER.debug(
                "tariff/#359: percentile fallback — rolling-24h window "
                "has %d / %d points (need ≥4); classifying as NORMAL",
                len(window_prices), len(self._prices_cache),
            )
            return None

        def _quantile(sorted_values: List[float], q: float) -> float:
            # #728: index picked by the module-level helper the
            # classifier also uses, so the breakpoint reported in the
            # diagnostic string and the one bucketing runs against are
            # always the same index.
            if not sorted_values:
                return 0.0
            return sorted_values[_quantile_index(len(sorted_values), q)]

        breaks: dict[str, Any]
        breaks = {
            "p10": _quantile(window_prices, 0.10),
            "p25": _quantile(window_prices, 0.25),
            "p75": _quantile(window_prices, 0.75),
            "p90": _quantile(window_prices, 0.90),
            # #728: the classifier buckets by rank against this list.
            # The four breakpoints above stay for the flat-day guard
            # and the diagnostic path string users read off the
            # ``tariff_classifier_path`` attribute.
            "values": window_prices,
        }
        # Degenerate distribution guard (M1 reviewer note): a flat or
        # near-flat day collapses every break to the same value, which
        # would classify every price as VERY_CHEAP and over-trigger
        # any cheap-window logic downstream.
        #
        # (#994, second review) The threshold was a flat 1 ct/kWh — an
        # ABSOLUTE cutoff in one currency, which is the #359 defect this
        # very branch cites twice while fixing it everywhere else (#417 at
        # 1.69/kWh, #549 three orders of magnitude away). A Sri Lankan day
        # with no spread at all never reached 0.01 and classified with full
        # confidence. RELATIVE now, at a fraction chosen to land on the old
        # 1 ct for a typical 0.30 European tariff, so no EUR/CHF install
        # changes bucket while every other currency starts working.
        # Scale from the prices' own MAGNITUDE, not their mean: a Dutch
        # solar-glut day runs from a few cents negative to a few cents
        # positive and averages nearly nothing, so a mean-relative cutoff
        # loses all traction exactly where this market spends its summer.
        #
        # …and the curve's own magnitude is not enough either, which is the
        # mirror of the bug this whole series is about. On a day that hovers
        # around zero, a purely curve-relative cutoff shrinks with it, and
        # a tenth of a cent of metering noise gets bucketed into the full
        # five tiers. The floor is the user's OWN configured import rate,
        # which carries their currency's scale without SEM having to know
        # what currency it is: spot may be giving energy away today, but
        # what they pay for a kWh has not changed, and a spread that is
        # negligible against THAT is not worth moving a load for.
        _scale = max(max((abs(v) for v in window_prices), default=0.0),
                     abs(float(getattr(self, "fallback_price", 0.0) or 0.0)))
        _flat_cutoff = (_scale * FLAT_DAY_SPREAD_FRACTION
                        if _scale else 1e-9)
        if (breaks["p90"] - breaks["p10"]) < _flat_cutoff:
            self._last_classifier_path = (
                f"percentile_fallback_flat_day("
                f"spread={breaks['p90'] - breaks['p10']:.4f})"
            )
            _LOGGER.debug(
                "tariff/#359: degenerate distribution — p90-p10=%.4f < 0.01 "
                "(%d window points); classifying as NORMAL",
                breaks["p90"] - breaks["p10"], len(window_prices),
            )
            return None
        self._last_classifier_path = (
            f"percentile_active("
            f"p10={breaks['p10']:.4f},p25={breaks['p25']:.4f},"
            f"p75={breaks['p75']:.4f},p90={breaks['p90']:.4f},"
            f"n={len(window_prices)})"
        )
        # Cached WITH the breaks: a later cache hit re-states it (#994).
        breaks["path"] = self._last_classifier_path
        _LOGGER.debug(
            "tariff/#359: rolling-24h percentile breaks — p10=%.4f "
            "p25=%.4f p75=%.4f p90=%.4f (%d window points)",
            breaks["p10"], breaks["p25"], breaks["p75"],
            breaks["p90"], len(window_prices),
        )
        self._percentile_breaks = breaks
        self._percentile_breaks_for = window_key
        return breaks

    @staticmethod
    def normalize_grid_import_surcharge(value: object) -> float:
        """Return a safe non-negative surcharge value, or ``0.0``."""
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return 0.0
        value = float(value)
        return value if math.isfinite(value) and value >= 0.0 else 0.0

    def get_current_import_rate(self) -> float:
        """Current effective import rate: raw spot + grid import surcharge.

        ``grid_import_surcharge`` is an explicit,
        constant per-kWh add-on applied to every IMPORTED kWh, so it is
        included here — this is the value that feeds the cost accumulators
        and savings break-even. Classification keeps the raw
        ``_read_current_price()`` (see ``get_price_level`` /
        ``get_tariff_data``).
        """
        # (#1077) …as a VALUE: markup, energy tax and VAT join here when the
        # price sensor is bare spot (``import_price_basis``). All zero is
        # exactly the old ``price + surcharge``.
        return self.import_rate_for(self._read_current_price())

    def effective_import_floor(self, raw_min: float) -> float:
        """Scale a raw forecast minimum to the all-in import rate (#531).

        ``upcoming_prices`` carry whatever the price entity reports: raw
        spot (no fees/tax) for some Nord Pool / ENTSO-E shapes, all-in for
        Tibber. The arbitrage break-even must compare export against what
        the user actually *pays* to recharge — so scale the raw forecast by
        the ratio of the live all-in import rate to the current curve slot.

        When the curve and the entity state agree (all-in providers) the
        factor is ≈1.0 and the value passes through unchanged. Only a real
        raw-vs-all-in mismatch (state all-in, curve raw spot) lifts it, and
        only ever *upward* — raw spot understates real cost, so correcting
        down would make arbitrage over-eager (the bug we're fixing). Below
        1.0 means the cheapest slot is genuinely cheaper than now, which we
        keep.

        The configured ``grid_import_surcharge`` is applied
        EXACTLY ONCE to every imported kWh, *after* the state-vs-curve
        correction. It must not enter the correction factor: the factor
        compares like-for-like raw spot (state vs curve), so we use the raw
        live rate — ``_read_current_price()`` — not ``get_current_import_rate()``
        which already adds the surcharge. Using the surcharged rate would
        inflate the factor by the surcharge ratio AND then add the surcharge
        again below — double counting (regression guard, #531 follow-up).
        """
        try:
            # Raw live rate (pre-surcharge) for like-for-like correction.
            live_raw = float(self._read_current_price())
            curve_now = self._cached_price_for(dt_util.now())
            if curve_now is not None and curve_now > 0.0 and live_raw > 0.0:
                factor = live_raw / float(curve_now)
                if factor > 1.0:
                    # (#1077) The value layer goes on AFTER the like-for-like
                    # correction, once, exactly like the surcharge (#1501:
                    # through the one list-price reader).
                    return self.import_rate_for(float(raw_min) * factor)
        except Exception:  # noqa: BLE001
            pass
        # No correction applied (identity path): the surcharge still
        # applies once to every imported kWh.
        return self.import_rate_for(float(raw_min))

    def _signed_export(self, val: float) -> float:
        """The feed-in price as SEM reads it — one sign rule for the live
        rate and every forecast slot (#1162), so a plan and the sensor can
        never disagree on which way a price points.

        The value is SIGNED (#523): on a dynamic/spot feed-in tariff the
        export price follows EPEX and is regularly NEGATIVE — meaning you
        *pay* to export. The old ``abs()`` turned that cost into a credit,
        which both mis-stated revenue and hid the signal SEM needs to stop
        exporting (curtail / self-consume) when export is negative.
        """
        # Amber's feed-in channel is sign-inverted (a NEGATIVE
        # value means you EARN); preserve the legacy abs() for
        # auto-detected Amber so those installs don't regress.
        # Every other dynamic provider (EPEX / Tibber / Nord
        # Pool) reports the signed spot price directly, where
        # negative means you PAY to export — SEM must see that.
        return abs(val) if self._provider_name == "amber" else val

    def get_current_export_rate(self) -> float:
        """(#1077) The export VALUE: the price read below, less the feed-in
        fee on the next kWh. With no fee it is that price, unchanged."""
        return self._export_value(self.get_current_spot_export_rate())

    def get_current_spot_export_rate(self) -> float:
        """Read export rate from feed-in entity if available, else static.

        The configured static ``export_rate`` is a credit and stays as-is;
        a feed-in entity's value goes through ``_signed_export`` (#523).
        """
        if self._feedin_entity:
            state = self.hass.states.get(self._feedin_entity)
            if state and state.state not in ("unknown", "unavailable"):
                try:
                    return self._signed_export(finite_float(state.state))
                except (ValueError, TypeError):
                    pass
        return self.export_rate

    def _read_export_curve(self) -> List[PricePoint]:
        """The feed-in price curve, raw from the provider (#1162).

        Read from the feed-in entity's own arrays, then from a forecast
        sibling when one is known. No brand names a sibling here: finding
        one is the crawler's job, by role. Same parsers and the same memo
        rule as the import curve: a plan asks this once per slot.
        """
        if not self._feedin_entity:
            return []
        fc_id = getattr(self, "_feedin_forecast_entity", None)
        state = self.hass.states.get(self._feedin_entity)
        fc_state = self.hass.states.get(fc_id) if fc_id else None
        # (#1162) the import curve's memo rule, not a copy: a silent entity
        # keeps one State object across midnight, and a "today" array must
        # still re-anchor to the new day.
        prior_gap = getattr(self, "_export_gap_seconds", None) or 3600.0
        key = self._curve_memo_key(state, fc_state, prior_gap)
        if key == getattr(self, "_export_memo_key", None):
            return self._export_memo
        pairs: List[Tuple[datetime, float]] = []
        for st in (state, fc_state):
            # (#994) attributes of an unreadable entity are its last word,
            # not what it says now.
            if not st or st.state in ("unknown", "unavailable"):
                continue
            pairs, _ = _parse_day_keyed(st.attributes)
            if not pairs:
                pairs, _ = _parse_forecast_list(st.attributes)
            if pairs:
                break
        curve: List[PricePoint] = []
        seen: set[datetime] = set()
        try:
            for dt, val in sorted(pairs, key=lambda p: p[0]):
                if dt in seen:
                    continue
                seen.add(dt)
                curve.append(PricePoint(timestamp=dt, price=val,
                                        currency=self.currency, level=None))
        except TypeError:
            # naive and aware stamps mixed — no curve beats a wrong one
            curve = []
        gap = (self._detect_interval(curve).total_seconds()
               if len(curve) >= 2 else 3600.0)
        if gap != prior_gap:
            # re-key on the curve's real slot length, as the import path does
            key = self._curve_memo_key(state, fc_state, gap)
        self._export_gap_seconds = gap
        self._export_memo_key = key
        self._export_memo: List[PricePoint]
        self._export_memo = curve
        return curve

    def get_export_rate_at(self, when: datetime) -> float:
        """What a kWh exported at ``when`` earns — for planning (#1162).

        The feed-in curve's slot covering ``when``; else the feed-in
        entity's value now; else the configured static rate. The same
        sign rule as the live rate, so the plan prices export at the
        number the sensors and the export cost use.
        """
        curve = self._read_export_curve()
        if curve:
            interval = self._detect_interval(curve)
            for p in curve:
                try:
                    if p.timestamp <= when < p.timestamp + interval:
                        # (#1077) the plan weighs the VALUE, as the live
                        # rate below does: the fee comes off every slot
                        return self._export_value(self._signed_export(p.price))
                except TypeError:
                    break  # naive/aware mismatch — fall back to now
        return self.get_current_export_rate()

    def _current_level_and_path(self) -> Tuple[Optional[PriceLevel], str]:
        """This moment's level and the path that produced it, together.

        (#994) Reading ``_last_classifier_path`` back off the instance
        after classifying was a second question, and any call in between
        answered it instead — the rig showed a ``normal`` shipped beside
        ``negative_price_shortcircuit``. One call, one pair.
        """
        # (#994) Load the curve BEFORE classifying against it. Without
        # this the answer depended on what else had run this cycle: called
        # first, the percentile breaks found an empty cache and refused;
        # called after any curve read, the same instant classified. The
        # parse is memoised, so asking costs nothing when the curve is
        # already in hand.
        self._read_prices_list()
        price, source = self._read_current_price_with_source()
        if source == "fallback":
            # Nothing was read. Classifying the configured constant is how
            # ``static`` cutoff mode published a confident level for an
            # install whose price entity had been dead for hours.
            self._last_classifier_path = "no_price_to_classify"
            return None, self._last_classifier_path
        level, path = self._classify_price_with_path(price)
        if path_has_no_reference(path):
            return None, path
        return level, path

    def _schedule_absence_word(self) -> str:
        """The word for slots this provider could not classify today.

        Recorded BY the pass that declined them (``_apply_levels``), not
        re-derived here: the three percentile fallbacks are properties of
        the CURVE READ — an empty cache, too few points, a day with no
        spread — so one word describes every unclassified slot in the day,
        and it is the word that read produced. An earlier version asked
        ``_current_level_and_path`` instead, which re-read the live price
        and made rendering a schedule depend on a price entity it had never
        needed.
        """
        return getattr(self, "_last_curve_absence", LEVEL_NO_PRICES)

    def has_cheap_rate(self) -> bool:
        # (#1385) A price that moves hour by hour has cheaper hours; which
        # ones is the classifier's job, hour by hour. Same answer as before
        # the question existed (``tariff_mode == "dynamic"``).
        return True

    def get_price_level(self) -> Optional[PriceLevel]:
        """(#994) ``None`` when the classifier had nothing to compare.

        The three documented fallbacks — an empty cache, fewer than four
        points, a flat day — used to resolve to NORMAL, so "no data" and
        "confirmed mid-priced" reached every consumer as the same word,
        while ``get_price_level_at`` answered ``None`` for the same hour.
        The two accessors disagreed by construction; they no longer do.
        """
        return self._current_level_and_path()[0]

    @staticmethod
    def _detect_interval(prices: List[PricePoint]) -> timedelta:
        """Slot length from the gap between the first two points.

        Hourly is the default; 15/30-min markets are detected from the
        data (gaps over an hour — e.g. a day boundary — are ignored).
        """
        if len(prices) >= 2:
            gap = (prices[1].timestamp - prices[0].timestamp).total_seconds()
            if 0 < gap <= 3600:
                return timedelta(seconds=gap)
        return timedelta(hours=1)

    def detect_slot_hours(self) -> Optional[float]:
        """Authoritative market slot length in hours (None if unknown).

        The battery scheduler uses this instead of inferring the slot
        length from gaps between its *selected* slots, which
        overestimates the duration for scattered selections (#485 F3).
        """
        prices = self._read_prices_list()
        if len(prices) < 2:
            return None
        return self._detect_interval(prices).total_seconds() / 3600.0

    def get_price_at(self, when: datetime) -> Optional[float]:
        """Price at ``when`` for planning: raw slot + grid import surcharge.

        The surcharge applies to every imported kWh, so optimisation /
        cost inputs see the all-in rate. Returns ``None`` when no data is
        known. The underlying raw ``PricePoint`` objects are untouched.
        """
        prices = self._read_prices_list()
        if not prices:
            return None
        interval = self._detect_interval(prices)
        for p in prices:
            if p.timestamp <= when < p.timestamp + interval:
                return self.import_rate_for(p.price)
        return None

    def known_until(self) -> Optional[datetime]:
        """(#1372) The last price point's start plus one slot. No prices at
        all = nothing is known (the earliest moment), not "no limit"."""
        prices = self._read_prices_list()
        if not prices:
            return datetime.min.replace(tzinfo=timezone.utc)
        return max(p.timestamp for p in prices) + self._detect_interval(prices)

    def price_changes(self, start: datetime, end: datetime) -> List[datetime]:
        """(#1456) Where the curve's price or level changes in
        ``(start, end)``: a point that differs from the one before it, the
        start of the first point, and the end of a point with no point
        right after it (no price from there).

        One pass over the list, read the way ``get_price_at`` reads it (a
        point lasts one interval). On an hourly market in a time zone
        whole hours from UTC every change is on the hour; a 15-minute
        market, or an hourly one in a zone at a half-hour offset, changes
        inside a planner's hour.
        """
        prices = self._read_prices_list()
        if not prices:
            return []
        interval = self._detect_interval(prices)
        out = set()
        prev_end = prev_word = None
        try:
            for p in sorted(prices, key=lambda q: q.timestamp):
                word = (p.price, p.level)
                if prev_end is None or p.timestamp != prev_end:
                    if prev_end is not None:
                        out.add(prev_end)       # a gap: no price from here
                    out.add(p.timestamp)
                elif word != prev_word:
                    out.add(p.timestamp)
                prev_end, prev_word = p.timestamp + interval, word
            if prev_end is not None:
                out.add(prev_end)
            return sorted(t for t in out if start < t < end)
        except TypeError:   # naive vs aware: no change is known
            return []

    def get_price_level_at(self, when: datetime) -> Optional[PriceLevel]:
        # The classified level of the series point covering ``when`` —
        # the same percentile classification price_is_cheap fires on.
        prices = self._read_prices_list()
        if not prices:
            return None
        interval = self._detect_interval(prices)
        for p in prices:
            if p.timestamp <= when < p.timestamp + interval:
                return p.level
        return None

    def get_tariff_data(self) -> TariffData:
        prices = self._read_prices_list()

        # ``_classify_price`` (via ``_get_percentile_breaks``) sets
        # ``self._last_classifier_path`` as a side-effect describing
        # which path produced the level — surface it on TariffData so
        # the sensor attribute documents the path.
        # (#994) The PUBLISHED level must be the same one the decision
        # layers get. Classifying directly here bypassed ``get_price_level``,
        # so a fallback path (`cache_empty`, `too_few_prices`, `flat_day`)
        # still showed a confident `normal` on the sensor while every
        # consumer correctly saw "unknown" — caught live on the .175 rig.
        price_level, classifier_path = self._current_level_and_path()
        now = dt_util.now()
        # Genuinely upcoming slots: the one in progress plus the future.
        # ``prices[:24]`` used to return the first 24 slots from midnight —
        # mostly the past by the afternoon, and never tomorrow's curve.
        # (#1418) Bounded by time, not by a count of points: 48 points were
        # 12 h on a 15-minute market, and tomorrow was drawn as unknown.
        interval = self._detect_interval(prices)
        upcoming = [p for p in prices if p.timestamp + interval > now]
        if upcoming:
            _until = upcoming[0].timestamp + UPCOMING_PRICES_HORIZON
            upcoming = [p for p in upcoming if p.timestamp < _until]
        data = TariffData(
            # For SpotMarketProvider the effective rate adds grid fees +
            # taxes on top of the raw spot price — report the effective
            # rate (it feeds the cost accumulators), but classify the
            # raw price: the cached distribution is raw spot too.
            current_import_rate=self.get_current_import_rate(),
            current_export_rate=self.get_current_export_rate(),
            price_level=price_level,
            level_absence=absence_for_path(classifier_path),
            currency=self.currency,
            # A user-configured entity never runs autodetection, so the
            # name stayed "unknown" in diagnostics (#359 dump). Report
            # it as "custom" — same name detect_provider would assign.
            provider=(
                self._provider_name
                if self._provider_name != "unknown"
                else ("custom" if self._price_entity else "unknown")
            ),
            is_dynamic=True,
            classifier_path=classifier_path,
            upcoming_prices=upcoming,
        )

        if prices:
            # #359: use the timestamp's local-tz date — see _get_percentile_breaks
            # for the same UTC-vs-local pitfall.
            today = now.date()
            today_prices = [
                p.price for p in prices
                if _local_date(p.timestamp) == today
            ]
            if today_prices:
                # These attributes accompany current_import_rate on the
                # import-rate sensor, so expose the same effective all-in
                # convention. Keep upcoming_prices raw: optimisation applies
                # the surcharge later via effective_import_floor(), and the
                # sensor publishes it through published_curve() (#1501).
                # (#1077) …and the same value layer, which is monotonic in
                # the price, so min stays min.
                data.today_min_price = self.import_rate_for(min(today_prices))
                data.today_max_price = self.import_rate_for(max(today_prices))
                data.today_avg_price = self.import_rate_for(
                    sum(today_prices) / len(today_prices))

            # Find next cheap window
            for p in prices:
                if p.timestamp > now and p.level in CHEAP_LEVELS:
                    data.next_cheap_window_start = p.timestamp
                    # Find end of cheap window
                    for p2 in prices:
                        if p2.timestamp > p.timestamp and p2.level not in CHEAP_LEVELS:
                            data.next_cheap_window_end = p2.timestamp
                            break
                    break

            # Find next expensive window
            for p in prices:
                if p.timestamp > now and p.level in EXPENSIVE_LEVELS:
                    data.next_expensive_window_start = p.timestamp
                    break

        self._value_fields(data)
        return data

    def find_cheapest_hours(
        self,
        hours_needed: float,
        within_hours: float = 24,
        prefer_consecutive: bool = False,
    ) -> List[PricePoint]:
        """Find the cheapest price slots covering ``hours_needed`` hours.

        Args:
            hours_needed: Charging time to cover, in hours. On sub-hourly
                markets (Amber 30-min, Tibber Pulse 15-min) this selects
                proportionally more slots — ``hours_needed`` slots would
                only cover a half/quarter of the requested time and the
                EV/battery planners would silently under-schedule
                (#274/H2).
            within_hours: Time horizon to look ahead. (Used to be a slot
                count, which shrank the lookahead to 6h on 15-min data.)
            prefer_consecutive: When True, return the cheapest *contiguous*
                block (lowest summed price) instead of the globally-cheapest
                scattered slots. Block-wise scheduling (#247) avoids
                fragmenting a charge across the night and reduces
                start/stop cycling on the charger. Falls back to scattered
                selection when fewer slots than needed are available.
        """
        prices = self._read_prices_list()
        now = dt_util.now()
        interval = self._detect_interval(prices)
        # Include the slot currently in progress (started <= now <
        # start+interval) so "is now cheap?" works at the top of a slot,
        # but not slots that already ended (the old fixed 1-hour lookback
        # included up to 3 stale slots on 15-min markets).
        # (#1566) The horizon is an end, as in the base class's steps: a slot
        # that starts at it is outside (the battery's night ends there).
        horizon = now + timedelta(hours=within_hours)
        future_prices = [
            p for p in prices
            if p.timestamp + interval > now and p.timestamp < horizon
        ]

        slots_needed = (
            math.ceil(hours_needed * 3600 / interval.total_seconds())
            if hours_needed > 0 else 0
        )
        if not future_prices or len(future_prices) < slots_needed:
            return future_prices

        if prefer_consecutive and slots_needed > 0:
            ordered = sorted(future_prices, key=lambda p: p.timestamp)
            best_start, best_sum = 0, None
            for i in range(0, len(ordered) - slots_needed + 1):
                window = ordered[i:i + slots_needed]
                total = sum(p.price for p in window)
                if best_sum is None or total < best_sum:
                    best_sum, best_start = total, i
            return ordered[best_start:best_start + slots_needed]

        # Cheapest scattered slots (default, back-compat behaviour).
        sorted_by_price = sorted(future_prices, key=lambda p: p.price)
        return sorted(sorted_by_price[:slots_needed], key=lambda p: p.timestamp)

    def get_charge_window_rate(
        self, hours: float = 4.0, within_hours: float = 12,
    ) -> Optional[float]:
        """Average price of the cheapest ``hours`` worth of upcoming slots.

        This is the rate a night charge would actually pay — the break-even
        input the battery scheduler needs (#1566: it asks one price step,
        ``BREAK_EVEN_STEP_H``, the cheapest slot ahead). Returns ``None``
        when no price data is known (caller falls back to static config
        rates).
        """
        slots = self.find_cheapest_hours(hours, within_hours=within_hours)
        if not slots:
            return None
        # Average of the raw selected slots, then apply the configured
        # grid import surcharge exactly once — it applies
        # to every imported kWh, and each selected slot is one kWh of
        # import. The raw ``PricePoint`` objects stay untouched.
        return self.import_rate_for(sum(p.price for p in slots) / len(slots))

    def get_next_daytime_rate(
        self, peak_start: int = 7, peak_end: int = 20,
        day: Optional[date] = None,
    ) -> Optional[float]:
        """Average price over the next daytime discharge window.

        (#1362) ``day``: only that day's slots — the day the plan is for.
        At an 18:00 trigger the rest of today is no part of tonight's
        charge.

        Averages all known FUTURE slots that fall into [peak_start,
        peak_end) local time: at the 21:00 evaluation that is tomorrow's
        published day-ahead daytime; at an after-midnight re-plan it is
        today's daytime. Returns ``None`` when no future daytime slots
        are known (caller falls back to static config rates).
        """
        prices = self._read_prices_list()
        if not prices:
            return None
        now = dt_util.now()
        day_prices = [
            p.price for p in prices
            if p.timestamp > now
            and peak_start <= dt_util.as_local(p.timestamp).hour < peak_end
            and (day is None or dt_util.as_local(p.timestamp).date() == day)
        ]
        if not day_prices:
            return None
        # Average of the raw future daytime slots, then apply the
        # configured grid import surcharge exactly once (per imported kWh).
        return self.import_rate_for(sum(day_prices) / len(day_prices))

    def price_series_fingerprint(self) -> Optional[int]:
        """Stable fingerprint of the known price series.

        Changes whenever new day-ahead prices arrive or existing values
        change — the battery scheduler compares this against the value
        captured at evaluation time to re-plan on price updates.
        Returns ``None`` when no prices are known.
        """
        prices = self._read_prices_list()
        if not prices:
            return None
        return hash(tuple(
            (p.timestamp.isoformat(), round(p.price, 6)) for p in prices
        ))

    def get_schedule_for_day(
        self, date: Optional[datetime] = None,
    ) -> List[Dict[str, Any]]:
        """Generate tariff schedule blocks from dynamic price forecast.

        Returns blocks with both the legacy ``tariff`` field (HT/NT, for the
        existing schedule card) and the richer ``level`` field (5-tier
        cheap/normal/expensive classification, for sem-today-plan-card and
        sem-price-card consumers — #282).

        Each block also carries ``avg_price`` so cards can show "0.10 CHF avg"
        without re-querying the curve.

        Returns:
            ``[{"start": "HH:MM", "end": "HH:MM", "tariff": "HT"|"NT",
                "level": "cheap"|..., "avg_price": float}, ...]``
        """
        prices = self._read_prices_list()
        target_date = (date or dt_util.now()).date()
        # #359-class bug: compare (and later label) in HA's local tz.
        # Nordpool emits UTC timestamps — a naked .date() shifts the
        # schedule by the UTC offset and drops the late-evening blocks.
        today_prices = sorted(
            [p for p in prices if _local_date(p.timestamp) == target_date],
            key=lambda p: p.timestamp,
        )
        if not today_prices:
            return []

        absent_word = self._schedule_absence_word()

        def _coarse_level(level: PriceLevel) -> str:
            """Collapse the 5-tier scale into 3 user-facing bands.

            cheap-ish → ``cheap``; expensive-ish → ``expensive``; rest →
            ``normal``. A slot NOBODY classified is none of the three and
            never reaches here — the caller carries its own absence word.
            (#994) It used to: ``None`` fell through both membership tests
            to a confident ``normal``, while the sibling diagnostic sixteen
            lines from the caller counted the same slots as absent, so one
            cycle published both answers about the same hours.
            """
            if level in CHEAP_LEVELS:
                return "cheap"
            if level in EXPENSIVE_LEVELS:
                return "expensive"
            return "normal"

        schedule: List[Dict[str, Any]] = []
        current_level: Optional[str] = None
        block_start: Optional[str] = None
        block_prices: List[float] = []

        def _close_block(end_time_str: str) -> None:
            if current_level is not None and block_start is not None and block_prices:
                # (#1501) on the sensor's basis, as the calendar's blocks
                # are: the chart draws it beside the sensor's own history.
                # The average first, then the fees, as ``today_avg`` does.
                avg = self.import_rate_for(
                    sum(block_prices) / len(block_prices))
                schedule.append({
                    "start": block_start, "end": end_time_str,
                    # An unclassified block is neither NT nor HT; saying "HT"
                    # would be the clock answering for the classifier again.
                    "tariff": ("NT" if current_level == "cheap"
                               else None if current_level in (LEVEL_FLAT,
                                                              LEVEL_NO_PRICES)
                               else "HT"),
                    "level": current_level,
                    "avg_price": round(avg, 4),
                })

        for p in today_prices:
            lvl = (p.level_absence or absent_word) if p.level is None \
                else _coarse_level(p.level)
            local_ts = _as_local(p.timestamp)
            time_str = f"{local_ts.hour:02d}:{local_ts.minute:02d}"
            if lvl != current_level:
                _close_block(time_str)
                block_start = time_str
                current_level = lvl
                block_prices = [p.price]
            else:
                block_prices.append(p.price)

        _close_block("24:00")
        return schedule


class SpotMarketProvider(DynamicTariffProvider):
    """EPEX SPOT market provider.

    Extends DynamicTariffProvider with spot-market specific features
    like negative price detection and day-ahead price availability.
    """

    def __init__(
        self,
        hass: HomeAssistant,
        price_entity: Optional[str] = None,
        export_rate: float = 0.075,
        grid_fees: float = 0.10,
        taxes: float = 0.05,
        currency: str = "EUR",
    ) -> None:
        super().__init__(
            hass,
            price_entity=price_entity,
            # Keyword args: positional would land export_rate in the
            # forecast_entity slot and corrupt the price forecast (#274/H4).
            export_rate=export_rate,
            cheap_threshold=0.05,  # 5 ct/kWh
            expensive_threshold=0.25,  # 25 ct/kWh
            currency=currency,
        )
        self.grid_fees = grid_fees
        self.taxes = taxes

    def get_current_import_rate(self) -> float:
        """Spot price + grid fees + taxes."""
        return self.import_rate_for(self._read_current_price())

    def import_rate_for(self, price: float) -> float:
        """(#1501) This provider's own sum, for every list price too."""
        return max(0, price + self.grid_fees + self.taxes)

    def has_negative_prices(self, hours: int = 24) -> bool:
        """Check if negative prices are expected in the next N hours."""
        prices = self._read_prices_list()
        now = dt_util.now()
        future = [p for p in prices if p.timestamp > now][:hours]
        return any(p.price < 0 for p in future)
