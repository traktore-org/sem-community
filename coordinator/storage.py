"""Storage module for SEM coordinator.

Handles persistence of energy data across Home Assistant restarts.
Uses two storage strategies:
- Energy totals: Frequently updated, uses delayed save (batched writes)
- Daily baselines: Infrequently updated, uses immediate save
"""
from __future__ import annotations

import logging
import math
import re
import time
from datetime import datetime
from typing import Dict, Any, Optional, Callable, cast

from homeassistant.core import HomeAssistant, Event
from homeassistant.const import EVENT_HOMEASSISTANT_STOP
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from ..const import DOMAIN
from ..consts.core import MAX_PLAUSIBLE_DAILY_KWH

_LOGGER = logging.getLogger(__name__)

# Storage version for migration support
STORAGE_VERSION = 1

# Delayed save interval for energy totals (seconds)
ENERGY_SAVE_DELAY = 60
# (#800) How often the energy store may hit disk mid-run for the battery-
# night record. Bounds unclean-reboot loss of the open night to this window.
ENERGY_SAVE_INTERVAL = 300
# Throttle interval for periodic daily-state writes (seconds). The daily store
# previously only reached disk on a graceful HA stop (async_delay_save resets
# its timer on every call, so under the continuous coordinator loop it never
# fired mid-run), so an unclean reboot lost the day's device-runtime progress.
# async_save_daily_throttled writes immediately at most this often instead.
DAILY_SAVE_INTERVAL = 120

# (#1024) Finished charging sessions kept for the EV card's session list —
# a year of daily sessions. ~120 bytes each; the whole list is well under
# the energy store's size, and it never rides on an entity attribute.
SESSION_HISTORY_MAX = 400

# (#1083) One small record per finished day (its tags), for the replay
# tool. ~200 bytes each; 400 days stay far under the daily store's size.
DAY_TAGS_MAX = 400

# (#1083) The Simulation tab keeps its last runs in the daily store: at most
# this many, each at most ``SIMULATION_RUN_DAYS_MAX`` day rows (~200 bytes:
# a year of rows is ~75 KB, three runs ~220 KB).
SIMULATION_RUNS_MAX = 3
SIMULATION_RUN_DAYS_MAX = 365

# (#563, #1295) The rows the load check repairs, each with the largest value
# it can hold. A value above it was read in the wrong unit (Wh as kWh) and is
# dropped. A year holds 366 days at the daily ceiling: a large solar array
# passes 100 MWh in a year. ``None`` = no fixed bound:
# * a lifetime total follows meters that count since they were fitted — a
#   Dutch P1 import counter read 122,342 kWh (#1294). Dropped at each restart,
#   the seed rebuilt the home from the import step alone. The seed compares
#   each lifetime total with its own counter instead (#551).
# * a cost row is money: a year in yen or forint, a month in rupiah, passes
#   100,000 in a normal home.
# A new row must be listed here; a test checks every calculator row is.
ACCUMULATOR_ROW_BOUNDS: Dict[str, Optional[float]] = {
    "accumulators": 100_000.0,
    "daily_accumulators": 100_000.0,
    "monthly_accumulators": 100_000.0,
    "yearly_accumulators": 366 * MAX_PLAUSIBLE_DAILY_KWH,
    "lifetime_accumulators": None,
    "daily_cost_accumulators": None,
    "monthly_cost_accumulators": None,
    "yearly_cost_accumulators": None,
}

# (#1522) What an older version wrote to the daily store and nothing reads
# now: the two totals behind the removed lifetime grid cost, and the lifetime
# row of the removed "exported at a negative price" counter. An old file
# still loads; these are dropped at load, so the next save leaves them out.
RETIRED_DAILY_KEYS: tuple[str, ...] = (
    "accumulated_cost", "accumulated_grid_import_kwh")
RETIRED_ACCUMULATOR_ROWS: Dict[str, tuple[str, ...]] = {
    "lifetime_accumulators": ("lifetime_grid_export_negative",),
}

# (#668) The keys of ``EnergyCalculator.get_state()`` that this layer carries.
#
# ONE list, deliberately. Before #668 the export and the import each had their
# own hand-written list and they had drifted apart twice: #351 M1 found the
# cost accumulators missing from both, and #668 found nine more still missing
# after it. Neither drift could announce itself — the calculator reads its
# state back with ``state.get(key, default)``, so a dropped key is
# indistinguishable from a fresh install.
#
# ``last_update`` is NOT here and that is intentional: the calculator emits its
# own integration timestamp, but on the way back in we deliberately hand it the
# *save* timestamp from ``_energy_data`` instead (see the export below). It is
# the one key whose two directions legitimately differ.
CALCULATOR_STATE_KEYS: tuple[str, ...] = (
    "published_flows",   # (#1382) daily flows as last published
    "daily_accumulators",
    "monthly_accumulators",
    "yearly_accumulators",
    "lifetime_accumulators",
    "daily_cost_accumulators",
    "monthly_cost_accumulators",
    "yearly_cost_accumulators",
    "yearly_seeded",
    # (#556) solar hardware-counter baselines
    "solar_counter_baselines",
    # (#658) EV wallbox-counter baselines
    "ev_counter_baselines",
    # (#812) a device's own meter baseline: without it the first step after
    # every restart is re-baselined and its kWh are never priced
    "meter_members",   # (#1417)
    "device_meter_last",
    # (#1228) an own meter's step over an outage, waiting for the house rows
    # over the same time: lost, a restart inside the wait drops it
    "device_meter_gaps",
    # (#1293) the time SEM saw and the flows an own meter's step is spread
    # over: lost, the first step after a short restart is shared against one
    # cycle's import
    "meter_watch",
    # (#1049) each charger's own counter baselines, and what each box drew
    # since its counter last moved
    "charger_counter_baselines",
    "ev_counter_pending",
    # (#628) grid/battery meter baselines, keyed by category
    "meter_baselines",
    "outage_hours",      # (#1511) the rows' mark and held time not booked
    # (#628) the CALENDAR-day EV mirror the home balance subtracts, and the
    # first day it was tracking. The latter must persist, or every restart
    # would look like the upgrade day and suppress the balance for good.
    "midnight_ev_baselines",
    "midnight_ev_since",
    # (#724) the deadline that opened the running EV day, and the day key it
    # produced. Both must persist: a restart that re-derives the day from the
    # CURRENT deadline re-buckets a day the user moved the deadline on, which
    # is the very thing ``_ev_reset_day`` defers.
    "ev_day_offset",
    "ev_day_key",
    # (#1176) the car day daily_ev last read from, and when it last rolled
    "ev_seen_day",
    "ev_rolled_at",
    # (#1432) the first device day this code published: device periods
    # running then say no last_reset
    "device_period_since",
    "device_period_kept",
    # (#668) lifetime running totals, summed at each day rollover. Dropped
    # since they were introduced, so ``lifetime_total_savings`` fell back to a
    # 7-day-average-rate ESTIMATE of the entire history after every restart
    # instead of the rate-weighted real figure — a plausible number, which is
    # why it was never reported.
    "accumulated_savings",
    "accumulated_battery_savings",
    "accumulated_export_revenue",
    "accumulated_self_consumed_kwh",
    "accumulated_export_kwh",
    # (#668) the 7-day rate window those estimates are built from, and the
    # once-per-year cost seeding flag — both also reset on every restart.
    "rate_history",
    "yearly_cost_seeded",
    # (#770) the battery's cost basis — which pools of the stored energy came
    # off the roof and which were bought, and for how much. Without this the
    # store forgets every purchase at restart and the next discharge is
    # credited the full import price again, which is the bug the whole row
    # exists to fix.
    "battery_provenance",
    # (#773) the sealed baseload days. Losing them re-arms the drift check's
    # "too little history" silence for two weeks after every reboot — the
    # exact window a post-upgrade sensor fault most needs catching in.
    "baseload_history",
    # (#1044) the first day the mirror held home members only. Lost, every
    # restart would look like the upgrade day and seal no day clean.
    "home_members_since",
    # (#1043) the counters the lifetime seed added up, per category. Lost,
    # every restart would read as a seed from before #1043 and re-seed.
    "lifetime_seed_counters",
    # (#1046) the EV day the car's flow rows were first booked on. Lost,
    # every restart would read as the upgrade day.
    "ev_flow_since",
    # (#1245) the battery sale's history was read into its rows. Lost, every
    # restart would ask the recorder again.
    "sale_history_read",
    # (#1295) a seed checked the lifetime home for the old 100 MWh bound.
    # Lost, every restart would rebuild the home from the counters again.
    "lifetime_home_checked",
)


def _copy_value(value: Any) -> Any:
    """Shallow-copy containers so a caller cannot mutate the live store."""
    if isinstance(value, dict):
        return dict(value)
    if isinstance(value, list):
        return list(value)
    return value


class SEMStorage:
    """Handles persistence of SEM data."""

    def __init__(self, hass: HomeAssistant, entry_id: str) -> None:
        """Initialize storage handler."""
        self.hass = hass
        self._entry_id = entry_id

        # Storage stores
        self._energy_store: Store[dict[str, Any]]
        self._energy_store = Store(
            hass, STORAGE_VERSION, f"{DOMAIN}_{entry_id}_energy"
        )
        self._daily_store: Store[dict[str, Any]]
        self._daily_store = Store(
            hass, STORAGE_VERSION, f"{DOMAIN}_{entry_id}_daily"
        )

        # Data containers
        self._energy_data: Dict[str, Any] = {}
        self._daily_data: Dict[str, Any] = {}

        # State tracking
        self._loaded = False
        self._shutdown_listener: Optional[Callable[..., Any]] = None
        # monotonic, for the throttles. "Never saved" is minus infinity, not
        # 0: time.monotonic() counts from the host's boot, so 0 read as "saved
        # at boot" and refused every save in the first minutes of uptime.
        self._last_daily_save_ts: float = float("-inf")
        self._last_energy_save_ts: float = float("-inf")
        self._closed = False   # (#1209) set by async_close on unload

    @property
    def is_loaded(self) -> bool:
        """Check if data has been loaded."""
        return self._loaded

    async def async_load(self) -> None:
        """Load all persisted data."""
        await self._load_energy_data()
        await self._load_daily_data()
        self._loaded = True
        self._register_shutdown_listener()

    #: (#1525) this entry never saved energy data, nor a sign: a new install
    no_energy_file = False

    async def _load_energy_data(self) -> None:
        """Load energy totals from storage."""
        try:
            stored = await self._energy_store.async_load()
            if stored:
                # Validate restored data ranges (#37)
                if not self._validate_energy_data(stored):
                    _LOGGER.warning("Energy data failed validation, starting fresh")
                    self._energy_data = self._get_default_energy_data()
                else:
                    self._energy_data = stored
                    _LOGGER.info(
                        "Loaded energy data: %d accumulators",
                        len(stored.get("accumulators", {})),
                    )
            else:
                self.no_energy_file = True
                _LOGGER.info("No persisted energy data found, starting fresh")
                self._energy_data = self._get_default_energy_data()
        except (OSError, ValueError, TypeError) as e:
            _LOGGER.warning("Failed to load energy data: %s", e)
            self._energy_data = self._get_default_energy_data()

    async def _load_daily_data(self) -> None:
        """Load daily baselines from storage.

        (#563) The calculator's accumulators (daily/monthly/yearly/
        lifetime/cost) live in THIS store — apply the same per-entry
        repair as the energy store so a single bad value (e.g. a
        pre-#551 ×1000-inflated lifetime counter) can never take the
        day's data down with it.
        """
        try:
            stored = await self._daily_store.async_load()
            if stored:
                if not self._validate_daily_data(stored):
                    _LOGGER.warning("Daily data failed validation, starting fresh")
                    self._daily_data = self._get_default_daily_data()
                else:
                    self._drop_retired(stored)
                    self._daily_data = stored
                    _LOGGER.info(
                        "Loaded daily data: %d baselines",
                        len(stored.get("baselines", {})),
                    )
            else:
                _LOGGER.info("No persisted daily data found, starting fresh")
                self._daily_data = self._get_default_daily_data()
        except (OSError, ValueError, TypeError) as e:
            _LOGGER.warning("Failed to load daily data: %s", e)
            self._daily_data = self._get_default_daily_data()

    @staticmethod
    def _drop_retired(data: Dict[str, Any]) -> None:
        """(#1522) Take out what an older version stored and nothing reads."""
        for key in RETIRED_DAILY_KEYS:
            data.pop(key, None)
        for row, names in RETIRED_ACCUMULATOR_ROWS.items():
            if isinstance(data.get(row), dict):
                for name in names:
                    data[row].pop(name, None)

    @staticmethod
    def _validate_energy_data(data: Any) -> bool:
        """Validate + repair restored energy data (#37, #563).

        Catches corrupted storage (partial writes, disk errors) before
        the values propagate into energy sensors.

        Returns False only for STRUCTURAL corruption (wrong types) —
        that discards the store. Per-entry problems (non-numeric or
        out-of-range values) are repaired in place by dropping just the
        offending accumulator: #563 proved the all-or-nothing version
        destroyed data — one ×1000-inflated lifetime counter (pre-#551
        Wh-as-kWh reads) tripped the 100 MWh cap on the upgrade restart
        and wiped every daily/monthly/cost accumulator with it. Since
        #1295 a lifetime total has no fixed bound (a meter can count past
        100 MWh): the seed checks it against its own counter.
        """
        if not isinstance(data, dict):
            return False

        if not SEMStorage._repair_accumulator_dicts(data):
            return False

        # Validate last_update timestamp if present
        last_update = data.get("last_update")
        if last_update is not None and not isinstance(last_update, str):
            _LOGGER.warning("Invalid last_update type: %s", type(last_update))
            return False

        return True

    @staticmethod
    def _validate_daily_data(data: Any) -> bool:
        """Validate + repair the daily store (#563).

        This store holds the calculator's real accumulators; same
        per-entry repair semantics as ``_validate_energy_data``.
        ``solar_counter_baselines`` (#556) is deliberately NOT in the
        whitelist — it holds nested dicts and a date string, which the
        numeric-value repair would mangle. The rows checked and their
        bounds are ``ACCUMULATOR_ROW_BOUNDS``."""
        if not isinstance(data, dict):
            return False
        return SEMStorage._repair_accumulator_dicts(data)

    @staticmethod
    def _repair_accumulator_dicts(data: Dict[str, Any]) -> bool:
        """Per-entry repair of the accumulator rows inside ``data``.

        Every row of ``ACCUMULATOR_ROW_BOUNDS`` the store holds is checked.
        Returns False only on STRUCTURAL corruption (a row that is not a
        dict). Bad entries are repaired in place: a value that is no finite
        number is dropped, and so is one above its row's bound (day, month
        and year rebuild; lifetime and cost rows have no bound, #1295).
        Negative daily values are clamped to 0."""
        for acc_key, bound in ACCUMULATOR_ROW_BOUNDS.items():
            accumulators = data.get(acc_key)
            if accumulators is None:
                continue
            if not isinstance(accumulators, dict):
                _LOGGER.warning("Storage key '%s' is not a dict", acc_key)
                return False
            dropped = []
            for key, value in accumulators.items():
                if (not isinstance(value, (int, float))
                        or isinstance(value, bool) or not math.isfinite(value)):
                    _LOGGER.warning(
                        "Non-numeric accumulator %s.%s=%s — dropping entry",
                        acc_key, key, value,
                    )
                    dropped.append(key)
                    continue
                if bound is not None and abs(value) > bound:
                    _LOGGER.warning(
                        "Accumulator %s.%s=%.1f kWh exceeds the %.0f kWh "
                        "limit — dropping entry (rest of the store is kept)",
                        acc_key, key, value, bound,
                    )
                    dropped.append(key)
                    continue
                # Daily accumulators should never be negative — except
                # (#1088) the CO2 correction, which is negative whenever the
                # grid is cleaner than the fixed average (it is kg, not kWh).
                if (acc_key == "daily_accumulators" and value < -0.01
                        and not str(key).startswith("co2_live_correction_")):
                    _LOGGER.warning(
                        "Negative daily accumulator %s=%.2f kWh — resetting to 0",
                        key, value,
                    )
                    accumulators[key] = 0.0
            for key in dropped:
                del accumulators[key]
        return True

    def _get_default_energy_data(self) -> Dict[str, Any]:
        """Get default energy data structure."""
        return {
            "accumulators": {},
            "previous_values": {},
            "last_update": None,
        }

    def _get_default_daily_data(self) -> Dict[str, Any]:
        """Get default daily data structure."""
        return {
            "baselines": {},
            "flow_accumulators": {},
            "daily_accumulators": {},
            "monthly_accumulators": {},
        }

    # Energy data accessors
    def get_accumulator(self, key: str) -> float:
        """Get energy accumulator value."""
        return cast(float, self._energy_data.get("accumulators", {}).get(key, 0.0))

    def set_accumulator(self, key: str, value: float) -> None:
        """Set energy accumulator value."""
        if "accumulators" not in self._energy_data:
            self._energy_data["accumulators"] = {}
        self._energy_data["accumulators"][key] = value

    def get_previous_value(self, key: str) -> Optional[float]:
        """Get previous power value for delta calculations."""
        return cast("Optional[float]", self._energy_data.get("previous_values", {}).get(key))

    def set_previous_value(self, key: str, value: float) -> None:
        """Set previous power value."""
        if "previous_values" not in self._energy_data:
            self._energy_data["previous_values"] = {}
        self._energy_data["previous_values"][key] = value

    def get_last_update(self) -> Optional[datetime]:
        """Get last update timestamp."""
        ts = self._energy_data.get("last_update")
        if ts:
            return datetime.fromisoformat(ts)
        return None

    # Daily data accessors
    def get_baseline(self, key: str) -> float:
        """Get daily baseline value."""
        return cast(float, self._daily_data.get("baselines", {}).get(key, 0.0))

    def set_baseline(self, key: str, value: float) -> None:
        """Set daily baseline value."""
        if "baselines" not in self._daily_data:
            self._daily_data["baselines"] = {}
        self._daily_data["baselines"][key] = value

    def get_flow_accumulator(self, key: str) -> float:
        """Get flow accumulator value."""
        return cast(float, self._daily_data.get("flow_accumulators", {}).get(key, 0.0))

    def set_flow_accumulator(self, key: str, value: float) -> None:
        """Set flow accumulator value."""
        if "flow_accumulators" not in self._daily_data:
            self._daily_data["flow_accumulators"] = {}
        self._daily_data["flow_accumulators"][key] = value

    def get_daily_accumulator(self, key: str) -> float:
        """Get daily energy accumulator."""
        return cast(float, self._daily_data.get("daily_accumulators", {}).get(key, 0.0))

    def set_daily_accumulator(self, key: str, value: float) -> None:
        """Set daily energy accumulator."""
        if "daily_accumulators" not in self._daily_data:
            self._daily_data["daily_accumulators"] = {}
        self._daily_data["daily_accumulators"][key] = value

    def get_monthly_accumulator(self, key: str) -> float:
        """Get monthly energy accumulator."""
        return cast(float, self._daily_data.get("monthly_accumulators", {}).get(key, 0.0))

    def set_monthly_accumulator(self, key: str, value: float) -> None:
        """Set monthly energy accumulator."""
        if "monthly_accumulators" not in self._daily_data:
            self._daily_data["monthly_accumulators"] = {}
        self._daily_data["monthly_accumulators"][key] = value

    # Device runtime persistence
    def get_device_runtimes(self) -> Dict[str, Dict[str, Any]]:
        """Get all persisted device runtimes."""
        return cast("Dict[str, Dict[str, Any]]", self._daily_data.get("device_runtimes", {}))

    def set_device_runtime(
        self, device_id: str, accumulated_sec: float, meter_day: str,
        accumulated_kwh: float = 0.0,
        counter_baseline_kwh: Optional[float] = None,
        counter_moved_at: Optional[str] = None,
    ) -> None:
        """Persist a device's daily runtime and daily energy.

        ``accumulated_kwh`` was a #559 leftover — a slot no caller ever wrote
        and nothing ever read. #768 fills it: the device's measured (or, when
        flagged, estimated) energy for the meter day.

        ``counter_baseline_kwh`` is the last reading of the device's own energy
        counter. Restoring it is what lets a same-day restart book the energy
        the meter recorded while HA was down instead of re-baselining and
        losing it. ``counter_moved_at`` (#1302): when SEM last saw that
        counter move up, as an ISO time — where the next step begins.
        """
        if "device_runtimes" not in self._daily_data:
            self._daily_data["device_runtimes"] = {}
        self._daily_data["device_runtimes"][device_id] = {
            "accumulated_sec": accumulated_sec,
            "accumulated_kwh": accumulated_kwh,
            "counter_baseline_kwh": counter_baseline_kwh,
            "counter_moved_at": counter_moved_at,
            "meter_day": meter_day,
        }

    def clear_daily_accumulators(self) -> None:
        """Clear daily accumulators for day rollover."""
        self._daily_data["daily_accumulators"] = {}
        self._daily_data["flow_accumulators"] = {}
        self._daily_data["device_runtimes"] = {}
        _LOGGER.debug("Cleared daily accumulators for new day")

    def clear_monthly_accumulators(self) -> None:
        """Clear monthly accumulators for month rollover."""
        self._daily_data["monthly_accumulators"] = {}
        _LOGGER.debug("Cleared monthly accumulators for new month")

    # Lifetime EV statistics (never reset)
    def get_lifetime_ev_stats(self) -> Dict[str, float]:
        """Get lifetime EV charging statistics."""
        return cast("Dict[str, float]", self._energy_data.get("lifetime_ev", {
            "total_energy_kwh": 0.0,
            "total_solar_kwh": 0.0,
            "total_grid_kwh": 0.0,
            "total_battery_kwh": 0.0,
            "total_cost": 0.0,
            "total_sessions": 0,
        }))

    def update_lifetime_ev_stats(self, session_energy: float, solar_energy: float,
                                  grid_energy: float, battery_energy: float,
                                  cost: float) -> None:
        """Add completed session to lifetime stats."""
        stats = self.get_lifetime_ev_stats()
        stats["total_energy_kwh"] = round(stats["total_energy_kwh"] + session_energy, 2)
        stats["total_solar_kwh"] = round(stats["total_solar_kwh"] + solar_energy, 2)
        stats["total_grid_kwh"] = round(stats["total_grid_kwh"] + grid_energy, 2)
        stats["total_battery_kwh"] = round(stats["total_battery_kwh"] + battery_energy, 2)
        stats["total_cost"] = round(stats["total_cost"] + cost, 2)
        stats["total_sessions"] = stats["total_sessions"] + 1
        self._energy_data["lifetime_ev"] = stats

    # EV session state persistence
    def get_ev_session_state(self) -> Dict[str, Any]:
        """Get persisted EV session state for restart recovery."""
        return cast("Dict[str, Any]", self._daily_data.get("ev_session", {}))

    def set_ev_session_state(self, state: Dict[str, Any]) -> None:
        """Persist EV session state (survives restarts)."""
        self._daily_data["ev_session"] = state

    # (#1436) The battery session — a restart resumes it, as the car's does.
    def get_battery_session_state(self) -> Dict[str, Any]:
        """The battery session's saved record, or {}."""
        state = self._daily_data.get("battery_session")
        return dict(state) if isinstance(state, dict) else {}

    def set_battery_session_state(self, state: Dict[str, Any]) -> None:
        """Rides the daily store with ``ev_session``. Lost, a restart cut
        the session to 0."""
        self._daily_data["battery_session"] = dict(state)

    # (#1069) The current 15-minute peak slot — a restart resumes it spent.
    def get_peak_slot_state(self) -> Dict[str, Any]:
        """The slot tracker's saved state (``PeakSlotTracker.to_state``)."""
        return cast("Dict[str, Any]", self._daily_data.get("peak_slot", {}))

    def set_peak_slot_state(self, state: Dict[str, Any]) -> None:
        """Rides the daily store: written on a clean stop and every two
        minutes, so a restart lands back inside the same slot with it."""
        self._daily_data["peak_slot"] = dict(state)

    # EV intelligence persistence (survives restarts and daily resets)
    def get_pv_performance_state(self) -> Dict[str, Any]:
        """(#867) The PV analyzer's monthly history.

        Degradation compares a month against the same month a year earlier
        and needs 13 of them. The list used to live only in memory, so no
        install ever held more than the months since its last restart —
        which is why the verdict read 0.0 on systems with years of
        production.
        """
        return cast("Dict[str, Any]", self._energy_data.get("pv_performance", {}))

    def set_pv_performance_state(self, state: Dict[str, Any]) -> None:
        """Store the PV analyzer's monthly history.

        Mutates the energy data and lets the existing delayed save carry it,
        exactly as its siblings do — a synchronous write here would fsync on
        a month boundary for no benefit.
        """
        self._energy_data["pv_performance"] = state

    def get_ev_intelligence_state(self) -> Dict[str, Any]:
        """Get persisted EV intelligence state (taper, SOC, health)."""
        return cast("Dict[str, Any]", self._energy_data.get("ev_intelligence", {
            "last_full_charge": None,
            "energy_since_full": 0.0,
            "ev_consumption_profile": {},
            "session_history": [],
            "battery_health_samples": [],
        }))

    def set_ev_intelligence_state(self, state: Dict[str, Any]) -> None:
        """Store the PRIMARY detector's state. (#635) MERGES over the existing
        dict instead of replacing it — the per-charger states under
        ``chargers`` and the bounded ``session_history`` live in the same
        dict and were silently wiped by the wholesale replace every cycle
        (the restart-blank estimated-SOC bug: restore read ``chargers.<cid>``
        that no save path ever preserved)."""
        current = self._energy_data.get("ev_intelligence") or {}
        preserved = {k: current[k] for k in ("chargers", "session_history")
                     if k in current}
        merged = dict(state)
        merged.update(preserved)
        self._energy_data["ev_intelligence"] = merged

    def set_per_charger_intelligence_state(self, cid: str, state: Dict[str, Any]) -> None:
        """(#635) Persist one charger's taper/estimated-SOC state under
        ``ev_intelligence.chargers.<cid>`` — the key the boot-time restore
        has always read but nothing ever wrote."""
        intel = self._energy_data.get("ev_intelligence") or {}
        chargers = intel.get("chargers") or {}
        chargers[cid] = state
        intel["chargers"] = chargers
        self._energy_data["ev_intelligence"] = intel

    # Measured watts-per-amp persistence (#638 night 2) — the learned
    # W/A EMA survives restarts so the energy packer never falls back
    # to nameplate right after a deploy. In-memory only, the 23:36
    # restart reset it and the 23:46 re-plan sized the EV floor at
    # 6.9 kW nameplate, found no slot under the peak, and yielded a car
    # that then charged at 4.54 kW. Same rule as the sign locks below:
    # learned state that gates behaviour is not allowed to die at boot.
    def get_wpa_learner_state(self) -> Dict[str, Any]:
        """(#846) The per-setpoint watts-per-amp learner's buckets."""
        return dict(self._energy_data.get("wpa_learner") or {})

    def set_wpa_learner_state(self, state: Dict[str, Any]) -> None:
        """(#846) Persisted every cycle, saved by the normal throttled
        cycle. Learned state that gates behaviour is not allowed to die at
        boot (#638 night 2) — and the cold-start replay from the recorder
        exists precisely for the boot where this is empty."""
        self._energy_data["wpa_learner"] = dict(state or {})

    def get_energy_plan_state(self) -> Dict[str, Any]:
        """(#638) Tonight's stamped plan + period + demand signature —
        a reboot must not silently reshuffle a night the actuation is
        steering by (the Aug-5 note, made acute 00:20 on 08-09).

        ``overnight_plan`` is the same state under the planner's old name.
        An upgrade at 23:50 is still a reboot mid-night, and the whole point
        of persisting the stamp is that such a reboot changes nothing."""
        return (cast("Dict[str, Any]", self._energy_data.get("energy_plan")
                or self._energy_data.get("overnight_plan", {})))

    def set_energy_plan_state(self, state: Dict[str, Any]) -> None:
        """(#638) Persist the stamp; saved by the normal delayed-save
        cycle — an abrupt kill before a save degrades to the old
        re-plan-on-boot, never to a corrupt night.

        The legacy key is retired on the first write: read once, then gone,
        so a later boot can never pick up the pre-rename night."""
        self._energy_data["energy_plan"] = dict(state)
        self._energy_data.pop("overnight_plan", None)

    def get_plan_overrides(self) -> Dict[str, Any]:
        """(#1085 Part B) One-off per-device overrides, raw (still JSON
        shape — ``plan_override.deserialize`` turns this into
        ``PlanOverride`` records). Nobody re-sets a "don't charge
        tonight" at 2am, so this must survive a restart same as the
        energy plan stamp above."""
        return cast("Dict[str, Any]", self._energy_data.get("plan_overrides", {}))

    def set_plan_overrides(self, state: Dict[str, Any]) -> None:
        """(#1085 Part B) Persist the override set; saved by the same
        delayed-save cycle as ``set_energy_plan_state``."""
        self._energy_data["plan_overrides"] = dict(state)

    # (#755) The third number: what each demand actually DID. Durable on
    # purpose — a night spans midnight and the daily bucket empties there,
    # so the per-device runtime accumulators cannot carry a night's outcome.
    # This is also the learner's only training set, which makes losing it at
    # boot a slow, silent regression rather than a visible one.
    def get_demand_outcome_state(self) -> Dict[str, Any]:
        """(#755) The open night's per-demand record plus night history."""
        return cast("Dict[str, Any]", self._energy_data.get("demand_outcomes", {}))

    def set_demand_outcome_state(self, state: Dict[str, Any]) -> None:
        """(#755) Persist the outcome record; delayed-save like the stamp."""
        self._energy_data["demand_outcomes"] = dict(state)

    # (#800) The battery's night — drain / refill / clipping series the
    # #778 budget will consume. Durable for the same reason as the
    # demand outcomes: a night spans midnight, and this is a training
    # set whose loss at boot would be a slow silent regression.
    def get_battery_night_state(self) -> Dict[str, Any]:
        return cast("Dict[str, Any]", self._energy_data.get("battery_nights", {}))

    def set_battery_night_state(self, state: Dict[str, Any]) -> None:
        self._energy_data["battery_nights"] = dict(state)

    # (#1575 r2, class 222) What the battery plan of the window in force
    # stands on: the level the night is counted from, the charge job and
    # the verdict in force. In memory only, a restart mid-night counted the
    # whole need again and brought back a charge that had ended.
    def get_battery_scheduler_state(self) -> Dict[str, Any]:
        return cast("Dict[str, Any]",
                    self._energy_data.get("battery_scheduler_night", {}))

    def set_battery_scheduler_state(self, state: Dict[str, Any]) -> None:
        self._energy_data["battery_scheduler_night"] = dict(state)

    # (#970) Whether the peak hold last let go — its return gap must outlive
    # a restart, or a pack inside the gap is held again at every boot.
    def get_peak_hold_released(self) -> bool:
        return bool(self._energy_data.get("peak_hold_released", False))

    def set_peak_hold_released(self, released: bool) -> None:
        self._energy_data["peak_hold_released"] = bool(released)

    # (#778) The forecast ledger — "on day D we said D+h would make X; D+h made
    # Y", per horizon. Durable for the same reason as the night records: it is a
    # training set that takes a season to build, and losing it at boot would be
    # a slow silent regression back to trusting every horizon equally.
    def get_forecast_ledger_state(self) -> Dict[str, Any]:
        return cast("Dict[str, Any]", self._energy_data.get("forecast_ledger", {}))

    def set_forecast_ledger_state(self, state: Dict[str, Any]) -> None:
        self._energy_data["forecast_ledger"] = dict(state)

    def get_source_ledgers_state(self) -> Dict[str, Any]:
        """(#822) One forecast ledger per INSTALLED source, keyed by name."""
        return cast("Dict[str, Any]", self._energy_data.get("forecast_source_ledgers", {}))

    def set_source_ledgers_state(self, state: Dict[str, Any]) -> None:
        self._energy_data["forecast_source_ledgers"] = dict(state)

    def get_ev_wpa_state(self) -> Dict[str, float]:
        """Get the persisted per-charger measured-W/A EMA."""
        return cast("Dict[str, float]", self._energy_data.get("ev_wpa_ema", {}))

    def set_ev_wpa_state(self, state: Dict[str, float]) -> None:
        """Persist the per-charger measured-W/A EMA."""
        self._energy_data["ev_wpa_ema"] = dict(state)

    # Sign-detection persistence (#476 item 5) — locked grid/battery
    # sign flags survive restarts so the autodetect can't re-learn a
    # wrong sign from ambiguous post-reboot samples.
    def get_sign_state(self) -> Dict[str, Any]:
        """Get persisted sign-detection lock state."""
        return cast("Dict[str, Any]", self._energy_data.get("sign_state", {}))

    def set_sign_state(self, state: Dict[str, Any]) -> None:
        """Persist sign-detection lock state."""
        self._energy_data["sign_state"] = state

    def get_battery_sign_basis(self) -> Optional[Dict[str, Any]]:
        """(#1208) The one-battery sign as a build since #1208 last saved it
        (``SensorReader.export_battery_basis``). A key of its own: an older
        build writes ``sign_state`` again from the keys it knows, but keeps
        the store's other keys."""
        return self._energy_data.get("battery_sign_basis")

    def set_battery_sign_basis(self, basis: Dict[str, Any]) -> None:
        self._energy_data["battery_sign_basis"] = dict(basis)

    # Legionella timestamp persistence (#508 I2) — without this, driving
    # the legionella cycle (#508 C1) would force a disinfection run on
    # every restart, since a None timestamp reads as "overdue".
    def get_capability_verdicts(self) -> Dict[str, bool]:
        """(#996) The last verdict each runtime capability had from a read
        taken while Home Assistant was running — the fallback at setup,
        when the live read has not been asked yet."""
        raw = self._energy_data.get("capability_verdicts")
        if not isinstance(raw, dict):
            return {}
        return {k: v for k, v in raw.items() if isinstance(k, str) and isinstance(v, bool)}

    def set_capability_verdict(self, name: str, value: bool) -> bool:
        """(#996) Store one running-time verdict. True when it changed."""
        current = self.get_capability_verdicts()
        if current.get(name) is value:
            return False
        current[name] = bool(value)
        self._energy_data["capability_verdicts"] = current
        return True

    def get_legionella_time(self) -> Optional[str]:
        """Get the persisted last-legionella ISO timestamp, or None."""
        return self._energy_data.get("legionella_last_time")

    def get_legionella_run_hours(self) -> Optional[float]:
        """(#1368) How long the last Legionella run took (h), or None."""
        v = self._energy_data.get("legionella_run_hours")
        return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) and 0 < v < 24 else None

    def set_legionella_run_hours(self, hours: float) -> None:
        if 0 < float(hours) < 24:
            self._energy_data["legionella_run_hours"] = round(float(hours), 2)

    def set_legionella_time(self, iso_ts: Optional[str]) -> None:
        """Persist the last-legionella ISO timestamp."""
        if iso_ts:
            self._energy_data["legionella_last_time"] = iso_ts

    # (#1323) A heat pump SEM stepped down: what a restart needs to take it
    # back (the action, and the setpoint to restore), by device id.
    def get_step_down_state(self) -> Dict[str, Any]:
        value = self._energy_data.get("step_down_state")
        return dict(value) if isinstance(value, dict) else {}

    def set_step_down_state(self, state: Dict[str, Any]) -> None:
        self._energy_data["step_down_state"] = dict(state or {})

    # (#1081) The setpoint a unit showed before SEM moved it, by device id:
    # what a restart needs to put it back.
    def get_setpoint_memo_state(self) -> Dict[str, Any]:
        value = self._energy_data.get("setpoint_memo_state")
        return dict(value) if isinstance(value, dict) else {}

    def set_setpoint_memo_state(self, state: Dict[str, Any]) -> None:
        self._energy_data["setpoint_memo_state"] = dict(state or {})

    # (#1323) A climate unit that picks heat or cool itself: the season in
    # force and when it began, by device id — so a restart keeps the dead
    # band and the day's dwell instead of deciding anew.
    # (#1081) each heat pump's COP learner: ``{device_id: state}``
    def get_cop_learn_state(self) -> Dict[str, Any]:
        value = self._energy_data.get("cop_learn_state")
        return dict(value) if isinstance(value, dict) else {}

    def set_cop_learn_state(self, state: Dict[str, Any]) -> None:
        self._energy_data["cop_learn_state"] = dict(state or {})

    # (#1081) each unit's free-running drift rows, kept 14 days:
    # ``{device_id: {"hours": [[hour, slope, mean, outdoor, n], ...]}}``.
    # Record only — nothing in the plan reads it.
    def get_drift_state(self) -> Dict[str, Any]:
        value = self._energy_data.get("drift_state")
        return dict(value) if isinstance(value, dict) else {}

    def set_drift_state(self, state: Dict[str, Any]) -> None:
        self._energy_data["drift_state"] = dict(state or {})

    def get_season_state(self) -> Dict[str, Any]:
        value = self._energy_data.get("season_state")
        return dict(value) if isinstance(value, dict) else {}

    def set_season_state(self, state: Dict[str, Any]) -> None:
        self._energy_data["season_state"] = dict(state or {})

    # Day-rollover decay bookkeeping (#645) — the date the virtual-SOC daily
    # decay LAST RAN, as an ISO date string. Distinct from the coordinator's
    # in-memory ``_tracker_date`` (which only owns the hour-bucket arrays):
    # without a persisted date, a restart that spans midnight initialises
    # "today" and the decay for the day just ended is skipped entirely.
    def get_last_decay_date(self) -> Optional[str]:
        """Get the ISO date the daily virtual-SOC decay last ran, or None."""
        value = self._energy_data.get("last_decay_date")
        return value if isinstance(value, str) else None

    def set_last_decay_date(self, iso_date: Optional[str]) -> None:
        """Persist the ISO date the daily virtual-SOC decay last ran."""
        if iso_date:
            self._energy_data["last_decay_date"] = iso_date

    def add_session_to_history(self, session: Dict[str, Any]) -> None:
        """Append a completed session to bounded history.

        (#1024) The bound is ``SESSION_HISTORY_MAX`` — a year of daily
        sessions — so the session list on the EV card can show a month
        view with totals. ONE writer: ``ev_control._update_session_tracking``,
        where the session ends, per charger.
        """
        state = self.get_ev_intelligence_state()
        history = state.get("session_history", [])
        history.append(session)
        if len(history) > SESSION_HISTORY_MAX:
            history = history[-SESSION_HISTORY_MAX:]
        state["session_history"] = history
        self._energy_data["ev_intelligence"] = state

    def get_session_history(self) -> list[Any]:
        """Get EV session history (bounded to ``SESSION_HISTORY_MAX``)."""
        state = self.get_ev_intelligence_state()
        return cast("list[Any]", state.get("session_history", []))

    def unit_ids_used(self, kind: str) -> set[str]:
        """(#1421) Every id ``kind`` (``ev_chargers``, ``heat_pumps``) had:
        the ids noted at setup, and the ids this store keeps data under —
        so a unit removed before the note existed counts too. A new unit
        must not get one of them (``unit_ids.next_unit_id``). Each part is
        read on its own: a bad one adds nothing and hides no other."""
        def _dict(store: dict[str, Any], key: str) -> dict[str, Any]:
            value = store.get(key) if isinstance(store, dict) else None
            return value if isinstance(value, dict) else {}

        out: set[str] = set()
        noted = _dict(self._energy_data, "unit_ids_used").get(kind)
        if isinstance(noted, list):
            out |= {str(i) for i in noted if isinstance(i, str) and i}
        if kind == "ev_chargers":
            intel = _dict(self._energy_data, "ev_intelligence")
            history = intel.get("session_history")
            if isinstance(history, list):
                out |= {str(s.get("charger_id")) for s in history
                        if isinstance(s, dict) and s.get("charger_id")}
            out |= {str(c) for c in _dict(intel, "chargers") if c}
            daily = _dict(self._daily_data, "per_charger_daily")
            for part in ("date", "values", "calendar"):
                out |= {str(c) for c in _dict(daily, part) if c}
        elif kind == "heat_pumps":
            # the day runtime and meter reading, the learned COP and drift
            # rows, and the ledger's month, year and lifetime rows
            keys = set(_dict(self._daily_data, "device_runtimes"))
            keys |= set(_dict(self._energy_data, "cop_learn_state"))
            keys |= set(_dict(self._energy_data, "drift_state"))
            for name in CALCULATOR_STATE_KEYS:
                for row in _dict(self._daily_data, name):
                    # a unit's number, then its split, date or the end; the
                    # primary's ``device:heat_pump_2026_11`` is no unit
                    found = re.match(r"device:(heat_pump_\d{1,3})(?=[#_]|$)", str(row))
                    if found:
                        keys.add(found.group(1))
            out |= {str(k) for k in keys if re.fullmatch(r"heat_pump_\d+", str(k))}
        return out

    def note_unit_ids(self, kind: str, ids: Any) -> bool:
        """(#1421) Add ``ids`` to the ids ``kind`` had. True when new; the
        next energy save writes it."""
        record = self._energy_data.get("unit_ids_used")
        if not isinstance(record, dict):
            record = {}
        before: Any
        before = record.get(kind) if isinstance(record.get(kind), list) else []
        merged = sorted({str(i) for i in before if i} | {str(i) for i in ids or () if i})
        if merged == before:
            return False
        record[kind] = merged
        self._energy_data["unit_ids_used"] = record
        return True

    def get_day_tags(self) -> list[Any]:
        """(#1083) The stored day tags, oldest first."""
        tags = self._daily_data.get("day_tags")
        return list(tags) if isinstance(tags, list) else []

    def put_day_tag(self, record: Dict[str, Any]) -> None:
        """(#1083) Store one day's tags; a second record for the same date
        replaces the first. Bounded to ``DAY_TAGS_MAX`` days."""
        date = str(record.get("date") or "")
        if not date:
            return
        tags = [t for t in self.get_day_tags()
                if isinstance(t, dict) and t.get("date") != date]
        tags.append(dict(record))
        tags.sort(key=lambda t: str(t.get("date")))
        self._daily_data["day_tags"] = tags[-DAY_TAGS_MAX:]

    def get_simulation_runs(self) -> list[Any]:
        """(#1083) The stored Simulation runs, oldest first."""
        runs = self._daily_data.get("simulation_runs")
        return [r for r in runs if isinstance(r, dict)] if isinstance(runs, list) else []

    def put_simulation_run(self, run: Dict[str, Any]) -> None:
        """(#1083) Store one Simulation run; the same ``run_id`` replaces the
        old record. Last ``SIMULATION_RUNS_MAX`` kept, each with at most
        ``SIMULATION_RUN_DAYS_MAX`` day rows."""
        run_id = str(run.get("run_id") or "")
        if not run_id:
            return
        record = dict(run)
        result = record.get("result")
        if isinstance(result, dict) and isinstance(result.get("days"), list):
            result = dict(result)
            result["days"] = result["days"][-SIMULATION_RUN_DAYS_MAX:]
            record["result"] = result
        runs = [r for r in self.get_simulation_runs() if r.get("run_id") != run_id]
        runs.append(record)
        self._daily_data["simulation_runs"] = runs[-SIMULATION_RUNS_MAX:]

    # Save operations
    async def async_save_energy_delayed(self) -> None:
        """Save energy data with delayed write for performance.

        Batches multiple updates within ENERGY_SAVE_DELAY seconds.
        """
        if self._ended("delayed energy save"):
            return
        try:
            def get_data() -> Dict[str, Any]:
                return {
                    **self._energy_data,
                    "last_update": dt_util.now().isoformat(),
                }

            self._energy_store.async_delay_save(get_data, ENERGY_SAVE_DELAY)
            # (#762) No heartbeat here: scheduling a save is not an event
            # (1930 identical lines/day on .175). Saves log on completion/failure.
        except (OSError, TypeError) as e:
            _LOGGER.warning("Failed to schedule energy data save: %s", e)

    async def async_save_energy_now(self) -> bool:
        """Write the energy store to disk immediately (#645).

        Deliberately NOT ``async_save_energy_delayed``: ``async_delay_save``
        re-arms its timer on every call, so under the continuous coordinator
        update loop it never fires until updates pause — i.e. only at shutdown
        (same trap ``async_save_daily_throttled`` documents). A value that only
        exists to survive a restart cannot be written by a mechanism that only
        runs at a clean one; an unclean reboot would lose it every time.

        Only for rare, restart-critical writes — the decay date changes at most
        once a day. Do NOT reach for this in the per-cycle path.

        Returns True only when the write was made (#1375: a caller that must
        not go on before the data is on disk).
        """
        if self._ended("energy save"):
            return False
        try:
            await self._energy_store.async_save({
                **self._energy_data,
                "last_update": dt_util.now().isoformat(),
            })
            _LOGGER.debug("Saved energy data immediately")
            return True
        except (OSError, TypeError) as e:
            _LOGGER.warning("Failed to save energy data: %s", e)
            return False

    async def async_save_energy_throttled(self) -> None:
        """Write the energy store to disk, at most once per
        ENERGY_SAVE_INTERVAL seconds (#800 round 3).

        The cycle persist (every home, #1252) and the battery-night recorder
        write through here; a record whose whole point is surviving an
        UNCLEAN reboot cannot be
        written by ``async_delay_save`` (re-arms on every call → fires only
        at a graceful stop; see ``async_save_energy_now``'s docstring — the
        trap this file has now documented three times). Mirrors
        ``async_save_daily_throttled``: a real write, bounded.
        """
        now = time.monotonic()
        if now - self._last_energy_save_ts < ENERGY_SAVE_INTERVAL:
            return
        self._last_energy_save_ts = now
        await self.async_save_energy_now()

    async def async_save_daily(self) -> None:
        """Save daily data immediately."""
        if self._ended("daily save"):
            return
        try:
            await self._daily_store.async_save(self._daily_data)
            _LOGGER.debug("Saved daily data to storage")
        except (OSError, TypeError) as e:
            _LOGGER.warning("Failed to save daily data: %s", e)

    async def async_save_daily_throttled(self) -> None:
        """Write the daily store to disk immediately, at most once per
        DAILY_SAVE_INTERVAL seconds.

        Deliberately NOT async_delay_save: that resets its delay timer on
        every call, so under the continuous coordinator update loop it never
        fires until updates pause (i.e. only at shutdown). This throttle
        guarantees a real mid-run write, bounding unclean-reboot loss of the
        device-runtime counter (and the rest of the daily state) to one
        interval instead of the whole day.
        """
        now = time.monotonic()
        if now - self._last_daily_save_ts < DAILY_SAVE_INTERVAL:
            return
        self._last_daily_save_ts = now
        await self.async_save_daily()

    async def async_save_all(self) -> None:
        """Save all data immediately (for shutdown)."""
        if self._ended("save of all data"):
            return
        await self._async_write_all()

    async def _async_write_all(self) -> None:
        """Write both stores now. Only ``async_save_all`` (which asks
        ``_ended``) and ``async_close`` (which ends the store first) call it."""
        try:
            # Save energy data immediately
            energy_data = {
                **self._energy_data,
                "last_update": dt_util.now().isoformat(),
            }
            await self._energy_store.async_save(energy_data)
            _LOGGER.debug("Saved energy data on shutdown")

            # Save daily data
            await self._daily_store.async_save(self._daily_data)
            _LOGGER.debug("Saved daily data on shutdown")

            _LOGGER.info("All SEM data saved successfully")
        except (OSError, TypeError) as e:
            _LOGGER.error("Failed to save SEM data: %s", e)

    def _register_shutdown_listener(self) -> None:
        """Register shutdown listener to save data before HA stops."""
        if self._shutdown_listener is None:
            self._shutdown_listener = self.hass.bus.async_listen_once(
                EVENT_HOMEASSISTANT_STOP,
                self._handle_shutdown
            )
            _LOGGER.debug("Registered shutdown listener for data persistence")

    async def _handle_shutdown(self, event: Event) -> None:
        """Save all data before shutdown."""
        self._shutdown_listener = None   # a once-listener: HA dropped it
        _LOGGER.info("Handling shutdown, saving all SEM data...")
        await self.async_save_all()

    async def async_close(self) -> None:
        """(#1209) End this lifetime: write both stores now, then never again.

        A reload builds a new store that reads the files. A change still
        queued in ``async_delay_save`` is not on them: that save re-arms on
        every cycle, so it lands only once the cycles stop. The new lifetime
        started from the old state — "Reset sign detection" got its old signs
        back. And this store went on: its queued write and its HA-stop
        listener wrote the old lifetime's data over the new one's, and
        brought the files of a removed SEM back. ``async_unload_entry`` calls
        this on every unload.
        """
        if getattr(self, "_closed", False):
            return
        # Ended BEFORE the write: a cycle still running must not queue a
        # new write on this store while the one below waits for the disk.
        self._closed = True
        if getattr(self, "_shutdown_listener", None) is not None:
            self._shutdown_listener()  # type: ignore[misc]  # asked on the line above
            self._shutdown_listener = None
        if getattr(self, "_loaded", False):   # never write the empty containers of a failed load
            # also drops a queued write and its final-write hook (HA Store)
            await self._async_write_all()

    def _ended(self, what: str) -> bool:
        """(#1209) After ``async_close`` nothing of this lifetime writes:
        the files belong to the next store, or to nobody after a removal."""
        if getattr(self, "_closed", False):
            # the cycle's own queued save is expected here; any other write
            # is a change that will not be kept, so say it
            _LOGGER.log(logging.DEBUG if what == "delayed energy save" else logging.INFO,
                        "Skipped the %s: this SEM lifetime has ended", what)
            return True
        return False

    # State export/import for calculators
    def export_energy_calculator_state(self) -> Dict[str, Any]:
        """Hand the stored calculator state back on load.

        Both directions are driven by ``CALCULATOR_STATE_KEYS`` — see the note
        there for why that is one list and not two.

        Keys absent from the store are simply not emitted; ``restore_state``
        applies its own defaults, so an absent key and an explicitly-defaulted
        one are the same thing to the calculator, and emitting a default here
        would only mean guessing its type in a second place.
        """
        state: Dict[str, Any] = {
            key: _copy_value(self._daily_data[key])
            for key in CALCULATOR_STATE_KEYS
            if key in self._daily_data
        }
        # Deliberately the SAVE timestamp, not the calculator's own integration
        # timestamp: it bounds how much downtime the first cycle after a
        # restart would otherwise try to integrate over. The calculator's
        # MAX_INTEGRATION_GAP_SECONDS guard turns a stale one into a single
        # skipped cycle.
        state["last_update"] = self._energy_data.get("last_update")
        return state

    def import_energy_calculator_state(self, state: Dict[str, Any]) -> None:
        """Take the calculator's state on save. See export docstring."""
        for key in CALCULATOR_STATE_KEYS:
            if key in state:
                self._daily_data[key] = state[key]


    def export_forecast_tracker_state(self) -> Dict[str, Any]:
        """Export state for ForecastTracker."""
        return dict(self._daily_data.get("forecast_tracker", {}))

    def import_forecast_tracker_state(self, state: Dict[str, Any]) -> None:
        """Import state from ForecastTracker."""
        if state:
            self._daily_data["forecast_tracker"] = state
