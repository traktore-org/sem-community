"""(#778, #815) Reading long-term statistics for a backfill.

Home Assistant keeps hourly statistics indefinitely. The battery's night
backfill (``night_backfill``) reads them through this module: the lookback
it may ask for, and the recorder query itself.
"""

from __future__ import annotations

import datetime
from typing import TYPE_CHECKING, Any

from .units import RECORDER_UNITS

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

#: How far back to look. A year of evidence is plenty and keeps the recorder
#: query bounded; the ledger prunes to its own window afterwards anyway.
DEFAULT_LOOKBACK_DAYS: int = 365

# The bounds `services.yaml` declares for the backfill service. A selector
# is a UI hint only — a script, an automation or the Developer Tools YAML
# editor reaches the handler with any value at all, and it used to travel
# straight into a recorder statistics query. Enforced here rather than in the
# service handlers so every caller is covered.
MIN_LOOKBACK_DAYS: int = 14
MAX_LOOKBACK_DAYS: int = 730


def clamp_lookback_days(days: int) -> int:
    """The requested lookback, held inside the declared range.

    Clamped rather than rejected: someone asking for "all of it" means the
    maximum, not an error. Anything that is not a finite number at all falls
    back to the default — a service must not die on a typo.
    """
    try:
        value = int(days)
    except (TypeError, ValueError, OverflowError):
        return DEFAULT_LOOKBACK_DAYS
    if value != value:  # NaN never reaches here (int() raises), belt-and-braces
        return DEFAULT_LOOKBACK_DAYS
    return max(MIN_LOOKBACK_DAYS, min(MAX_LOOKBACK_DAYS, value))


async def read_statistics(hass: HomeAssistant, statistic_ids: list[Any], days: int) -> dict[str, dict[datetime.datetime, float]]:
    """``{statistic_id: {datetime: value}}`` from long-term hourly statistics.

    The seam. Statistics survive the recorder's own purge and SEM's status
    retention alike (both act on state rows), so this reaches history that the
    ``history`` API would already have dropped.

    Values are taken as ``state`` (a counter's reading at that hour) falling
    back to ``mean`` — the two shapes SEM's own sensors publish. Timestamps
    come back as local datetimes, because the caller's rules are expressed in
    the user's day boundaries, not UTC's.
    """
    from homeassistant.components.recorder import get_instance, statistics
    from homeassistant.util import dt as dt_util

    end = dt_util.now()
    start = end - datetime.timedelta(days=int(days))

    raw = await get_instance(hass).async_add_executor_job(
        statistics.statistics_during_period,
        hass, start, end, set(statistic_ids), "hour", RECORDER_UNITS,
        {"state", "mean"},
    )

    out = {}
    for stat_id, rows in (raw or {}).items():
        series = {}
        for row in rows:
            value = row.get("state")
            if value is None:
                value = row.get("mean")
            if value is None:
                continue
            ts: Any
            ts = row.get("start")
            if ts is None:
                continue
            if isinstance(ts, (int, float)):
                ts = dt_util.utc_from_timestamp(ts)
            series[dt_util.as_local(ts).replace(tzinfo=None)] = float(value)
        out[stat_id] = series
    return out
