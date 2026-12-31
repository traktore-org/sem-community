"""(#1487) Two things that keep SEM's money and HA's Energy Dashboard apart,
each named in a Repair:

* SEM cannot read the price it was told to read. It counts with a stand-in
  and its own price sensor shows no value. After a quarter of an hour that
  is worth saying.
* Both hold a TYPED price and the two are not the same number.

Nothing is said when the dashboard has no price at all (it shows no money,
so there is nothing to compare), when either side follows a sensor, or when
SEM's price changes over the day.
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional, Set, TYPE_CHECKING

from .repair_issues import (
    clear_dashboard_price_differs,
    clear_price_not_read,
    raise_dashboard_price_differs,
    raise_price_not_read,
)

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

#: how long a price must stay unread before the Repair says so: a price
#: source that misses one update is not news
PRICE_DARK_REPAIR_S = 900.0
SIDES = ("import", "export")


def dashboard_fixed_price(entries: Optional[List[Dict[str, Any]]]) -> Optional[float]:
    """The one typed price the Energy Dashboard counts this side with. None
    when it has no price, follows a sensor, keeps its own cost sensor, or
    holds several prices (two meters, day and night)."""
    numbers: Set[float] = set()
    for entry in entries or []:
        if entry.get("stat") or entry.get("entity"):
            return None
        try:
            number = float(entry.get("number"))  # type: ignore[arg-type]  # a None raises and is caught below
        except (TypeError, ValueError):
            return None
        numbers.add(round(number, 6))
    return numbers.pop() if len(numbers) == 1 else None


def sem_fixed_price(provider: Any, side: str) -> Optional[float]:
    """SEM's one fixed price for this side: the number the user typed, as SEM
    counts with it. None when the price changes over the day, follows a
    sensor, or SEM adds to it or takes from it (markup, tax, a feed-in
    fee): "type the same price in both" would not make the two agree."""
    try:
        if side == "import":
            if getattr(provider, "is_flat_import", None) is not True:
                return None
            typed = float(provider.peak_rate)
            counted = float(provider.get_current_import_rate())
        else:
            if getattr(provider, "_feedin_entity", None):
                return None
            typed = float(provider.export_rate)
            counted = float(provider.get_current_export_rate())
    except (TypeError, ValueError, AttributeError):
        return None
    return counted if abs(counted - typed) < 1e-9 else None


def prices_differ(a: float, b: float) -> bool:
    """More than rounding apart: half a percent, at least 0.0005."""
    return abs(a - b) > max(0.0005, 0.005 * max(abs(a), abs(b)))


class PriceChecks:
    """Raises and clears the two Repairs; remembers what it raised so a
    standing Repair is not written again every cycle."""

    def __init__(self) -> None:
        self._dark_since: Dict[str, float] = {}
        self._raised: Set[str] = set()
        # what the last look found, per check and side. Nothing yet: the
        # first look also clears a Repair an earlier load left standing (a
        # reload after the user changed the tariff starts here again).
        self._last: Dict[str, Any] = {}

    def run(self, hass: Any, provider: Any, ed_config: Any, *, currency: str,
            now_mono: float, dashboard_known: bool = True) -> None:
        """``dashboard_known`` False: the Energy Dashboard could not be asked
        this time, which is not "it has no price" — that check waits."""
        for side in SIDES:
            self._not_read(hass, provider, side, now_mono)
            if dashboard_known:
                self._differs(hass, provider, ed_config, side, currency)

    def _not_read(self, hass: HomeAssistant, provider: Any, side: str, now_mono: float) -> None:
        key = f"not_read_{side}"
        read = getattr(provider, "current_rate_is_read", None)
        dark = callable(read) and read(side) is False
        entity = getattr(provider, "_price_entity" if side == "import"
                         else "_feedin_entity", None)
        entity = entity if isinstance(entity, str) else ""
        if not dark:
            self._dark_since.pop(side, None)
            if key in self._raised or key not in self._last:
                clear_price_not_read(hass, side)
                self._raised.discard(key)
            self._last[key] = None
            return
        since = self._dark_since.setdefault(side, now_mono)
        if now_mono - since < PRICE_DARK_REPAIR_S:
            return
        # said once per sensor: the text names it, and a new name is news
        if key in self._raised and self._last.get(key) == entity:
            return
        raise_price_not_read(hass, side, entity=entity)
        self._raised.add(key)
        self._last[key] = entity

    def _differs(self, hass: HomeAssistant, provider: Any, ed_config: Any, side: str, currency: str) -> None:
        key = f"differs_{side}"
        prices = getattr(ed_config, "grid_prices", None)
        entries = prices.get(side) if isinstance(prices, dict) else None
        theirs = dashboard_fixed_price(entries)
        ours = sem_fixed_price(provider, side) if theirs is not None else None
        apart = theirs is not None and ours is not None and prices_differ(theirs, ours)
        shown = (theirs, ours) if apart else None
        if key in self._last and self._last[key] == shown:
            return
        self._last[key] = shown
        if apart:
            raise_dashboard_price_differs(hass, side, dashboard=theirs, sem=ours,  # type: ignore[arg-type]  # apart means both prices are known
                                          currency=currency)
            self._raised.add(key)
        else:
            clear_dashboard_price_differs(hass, side)
            self._raised.discard(key)
