"""(#1174) Stable reason codes — why a device's command changed, as a code.

Each decision family sets ONE of these where the decision is made
(``decide.py`` and ``charge_stability.py`` for chargers, ``decide_battery.py``
for batteries, ``surplus_controller.py`` and the load manager for loads).
The decision log carries the code and its few named numbers into every
record; the Why? card and the logbook turn it into a plain sentence from
ONE catalogue: the ``why_reason_<code>`` keys in
``dashboard/translations.json``, in every language.

The internal reason text stays beside the code, unchanged: it is what the
diagnostics and the observer surface read. A code changes no decision —
it is recorded, never read back by a decider.

Codes are part of the record's contract: rename one only together with
its catalogue key. ``PARAMS`` names the placeholders a code's sentence
uses; ``tests/test_1174_plain_reasons.py`` pins that every code here has a
sentence in all languages, that every sentence has a code, and that each
sentence uses exactly the placeholders listed.
"""
from __future__ import annotations

from typing import Dict, FrozenSet, Tuple

# ── chargers ─────────────────────────────────────────────────────────
CHARGER_OFF = "charger_off"
CHARGER_NO_CAR = "charger_no_car"
CHARGER_FULL = "charger_full"
CHARGER_MAX = "charger_max"
CHARGER_LOW_SUN = "charger_low_sun"
CHARGER_SUN = "charger_sun"
CHARGER_SUN_BATTERY = "charger_sun_battery"
CHARGER_BATTERY_FIRST = "charger_battery_first"
CHARGER_MIN_TODAY = "charger_min_today"
CHARGER_MIN_DONE = "charger_min_done"
CHARGER_PLAN_WAIT = "charger_plan_wait"
CHARGER_PLAN_WAIT_UNTIL = "charger_plan_wait_until"
CHARGER_DEADLINE = "charger_deadline"
CHARGER_TOP_UP = "charger_top_up"
#: (#1411) a thin sun hour: the spare sun plus the grid for the rest
CHARGER_SUN_PLUS_GRID = "charger_sun_plus_grid"
#: (#1469) by day, no hour before the deadline is cheaper: charge now
CHARGER_NO_CHEAPER_HOUR = "charger_no_cheaper_hour"
# (#1440) the thin-sun rule said no in a planned sun + grid block: why
CHARGER_THIN_SUN_BATTERY = "charger_thin_sun_battery"
CHARGER_THIN_SUN_BATTERY_PAYS = "charger_thin_sun_battery_pays"
CHARGER_THIN_SUN_LATER = "charger_thin_sun_later"
CHARGER_THIN_SUN_SUN_LATER = "charger_thin_sun_sun_later"
CHARGER_THIN_SUN_PEAK = "charger_thin_sun_peak"
CHARGER_THIN_SUN_UNKNOWN = "charger_thin_sun_unknown"
CHARGER_NO_NIGHT = "charger_no_night"
CHARGER_PEAK_PAUSE = "charger_peak_pause"
CHARGER_PEAK_SLOW = "charger_peak_slow"
CHARGER_PEAK_STOP = "charger_peak_stop"
CHARGER_PHASE_SLOW = "charger_phase_slow"
CHARGER_PHASE_STOP = "charger_phase_stop"
CHARGER_INPUTS_MISSING = "charger_inputs_missing"
CHARGER_CAR_DECLINED = "charger_car_declined"
CHARGER_START = "charger_start"
CHARGER_WAIT_STEADY = "charger_wait_steady"
CHARGER_DIP_HOLD = "charger_dip_hold"
CHARGER_DIP_STOP = "charger_dip_stop"
CHARGER_PHASE_SWITCH = "charger_phase_switch"
CHARGER_STOP_NOW = "charger_stop_now"
CHARGER_RAMP = "charger_ramp"
CHARGER_HOLD_STEADY = "charger_hold_steady"
CHARGER_PLAN_OVERRIDE_STOP = "charger_plan_override_stop"
CHARGER_PLAN_OVERRIDE_RUN = "charger_plan_override_run"
# (#1391) another party steers this charger; SEM yields and sends nothing
CHARGER_YIELDED = "charger_yielded"

# ── batteries ────────────────────────────────────────────────────────
BATTERY_OFF = "battery_off"
BATTERY_MANUAL_SELL = "battery_manual_sell"
BATTERY_MANUAL_SELL_HOLD = "battery_manual_sell_hold"
BATTERY_MANUAL_CHARGE = "battery_manual_charge"
BATTERY_NEGATIVE_PRICE = "battery_negative_price"
BATTERY_PLAN_CHARGE = "battery_plan_charge"
BATTERY_PLAN_WAIT = "battery_plan_wait"
BATTERY_PLAN_NONE = "battery_plan_none"
BATTERY_SELL = "battery_sell"
BATTERY_SELL_FORECAST = "battery_sell_forecast"
BATTERY_SELL_HOLD = "battery_sell_hold"
BATTERY_SELL_STOP = "battery_sell_stop"
BATTERY_CHARGE_STOP = "battery_charge_stop"
BATTERY_FEEDS_CAR = "battery_feeds_car"
BATTERY_HOUSE_HELD = "battery_house_held"
BATTERY_HOUSE_HELD_PEAK = "battery_house_held_peak"
# (#1362) kept through a one-price day (a weekend under a two-rate tariff)
# for the next dear hour
BATTERY_KEPT_FOR_DEAR = "battery_kept_for_dear"
# (#1506) saved for dearer hours: the battery cannot cover every hour until
# the sun refills it, so it waits in this one
BATTERY_SAVED_FOR_DEARER = "battery_saved_for_dearer"
BATTERY_HOUSE_BLIND = "battery_house_blind"
# (#1439) kept full until the cheap hours end: little sun is coming
BATTERY_KEEP_FULL = "battery_keep_full"
BATTERY_PEAK_HOLD = "battery_peak_hold"
BATTERY_PEAK_HOLD_COVER = "battery_peak_hold_cover"
BATTERY_CAR_NOT_ALLOWED = "battery_car_not_allowed"
BATTERY_CAR_LEVEL_UNKNOWN = "battery_car_level_unknown"
# (#1321) the card words this when the car level is known after all
BATTERY_CAR_LEVEL_KNOWN = "battery_car_level_known"
BATTERY_CAR_BELOW_FLOOR = "battery_car_below_floor"
BATTERY_CAR_BELOW_RESERVE = "battery_car_below_reserve"
BATTERY_CAR_LOW_SUN = "battery_car_low_sun"
BATTERY_CAR_SHARED = "battery_car_shared"
BATTERY_GRID_LOADS = "battery_grid_loads"
BATTERY_NORMAL = "battery_normal"
BATTERY_END_CHARGE = "battery_end_charge"
BATTERY_END_SELL = "battery_end_sell"
BATTERY_CHARGE_NO_ROOM = "battery_charge_no_room"
BATTERY_CHARGE_SLOWED = "battery_charge_slowed"
# (#1413) the start was asked and the adapter says it is not on: the row
# says so, never the reason the charge or sale was asked for
BATTERY_CHARGE_NOT_STARTED = "battery_charge_not_started"
BATTERY_SELL_NOT_STARTED = "battery_sell_not_started"
# (#1427) a limit was asked and this battery has no way to cap it: the
# row says SEM cannot, never that it limits
BATTERY_NO_LIMIT = "battery_no_limit"
# (#1569) a forced sale or grid charge was asked and this battery has no
# way to take it: the row says SEM cannot, never that it sells or charges
BATTERY_NO_SALE = "battery_no_sale"
BATTERY_NO_CHARGE = "battery_no_charge"
# (#1571) …because the sign setting makes the setpoint a number the sale
# power entity's range does not take: the row names the setting to change
BATTERY_SALE_NO_MINUS = "battery_sale_no_minus"
BATTERY_SALE_NO_PLUS = "battery_sale_no_plus"
BATTERY_CHARGE_SIGN = "battery_charge_sign"

# ── loads ────────────────────────────────────────────────────────────
# The first values predate the catalogue (#1084) and keep their spelling:
# they are already in recorded events.
LOAD_START = "start"
LOAD_ADJUST = "adjust"
LOAD_STOP = "stop"
LOAD_SOLAR = "solar"
LOAD_TIER1_BATTERY = "tier1_battery"
LOAD_TIER2_BATTERY = "tier2_battery"
LOAD_CHEAP_GRID = "cheap_grid"
LOAD_SURPLUS = "surplus"
LOAD_SURPLUS_SHORT = "surplus_short"
LOAD_TEARDOWN = "teardown"
LOAD_OVERNIGHT_END = "overnight_end"
LOAD_TARGET_MET = "target_met"
LOAD_DEPENDENCY = "dependency"
LOAD_PHASE_GUARD = "phase_guard"
LOAD_PHASE_SHED = "phase_shed"
LOAD_PEAK_SHED = "peak_shed"
LOAD_PEAK_RESTORE = "peak_restore"
LOAD_PLAN_WINDOW = "plan_window"
LOAD_VACATION = "vacation"
LOAD_MODE_OFF = "mode_off"
# (#1536) the user set goals (Keep at, run time, step-down, stop) that this
# Mode does not use. Published on the device row only: the registry adds
# them to the payload, no LoadIntent ever carries one.
LOAD_MODE_OFF_GOALS = "mode_off_goals"
LOAD_PEAK_ONLY_GOALS = "peak_only_goals"
LOAD_PLAN_CLOSED = "plan_closed"
LOAD_DAILY_MAX = "daily_max"
LOAD_STOP_CONDITION = "stop_condition"
LOAD_PLAN_WAIT = "plan_wait"
LOAD_NO_SOURCE = "no_source"
# (#1321) the card words these when the same decision is only held ("stays off"), not made now
LOAD_NO_SOURCE_HELD = "no_source_held"
LOAD_PEAK_SHED_HELD = "peak_shed_held"
LOAD_PHASE_GUARD_HELD = "phase_guard_held"
LOAD_SURPLUS_SHORT_HELD = "surplus_short_held"
# (#1102) the heater ladder: each rung names itself
LOAD_COMFORT_FLOOR = "comfort_floor"
# (#1344) too cold while the house is away: back above the limit, no further
LOAD_COMFORT_FLOOR_AWAY = "comfort_floor_away"
LOAD_COMFORT_GOAL = "comfort_goal"
# (#1349) Keep at reached at night from the house battery, not bought
LOAD_COMFORT_GOAL_BATTERY = "comfort_goal_battery"
# (#1349) it would heat from the house battery, but the battery is at its reserve
LOAD_BATTERY_RESERVE = "battery_reserve"
# (#1081) why a device asked the plan for nothing — the plan's coverage notes
LOAD_NOASK_MODE = "comfort_mode"
LOAD_NOASK_AWAY = "comfort_away"
LOAD_NOASK_NO_BAND = "comfort_no_band"
LOAD_NOASK_BAND_WRONG = "comfort_band_wrong"
LOAD_NOASK_NO_READING = "comfort_no_room_reading"
LOAD_NOASK_TOO_COLD = "comfort_too_cold"
LOAD_NOASK_SOLAR_ONLY = "comfort_solar_only"
LOAD_NOASK_WARM = "comfort_warm"
LOAD_NOASK_NOT_FAR = "comfort_not_far"
LOAD_NOASK_NO_MIN_RUNTIME = "load_no_min_runtime"
LOAD_LEGIONELLA = "legionella"
# (#1321) the user's one-off on a load: run now / not now
LOAD_OVERRIDE_RUN = "load_override_run"
LOAD_OVERRIDE_STOP = "load_override_stop"
# (#1369) the Legionella run started early, in a sunny hour
LOAD_LEGIONELLA_EARLY = "legionella_early"
# (#1335) a stop or a no-start says its own cause, never a start's sentence
LOAD_LEGIONELLA_END = "legionella_end"
LOAD_AT_TARGET = "at_target"
LOAD_NO_READING = "no_reading"
LOAD_DISABLED = "disabled"
# (#1335) on only: a stop for a short pool is due, the minimum run holds it
LOAD_MIN_RUN_HOLD = "min_run_hold"
# (#1323) a heat pump stepped down for a shortfall: grid power bought in an
# expensive hour, or the peak limit near
LOAD_STEP_DOWN_PRICE = "step_down_price"
LOAD_STEP_DOWN_PEAK = "step_down_peak"
LOAD_STEP_DOWN_END = "step_down_end"
# (#1323) a unit that picks heat or cool has no outdoor reading to pick from
LOAD_NO_SEASON = "no_season"

# ── the grid export limit (#1090) ────────────────────────────────────
EXPORT_NEGATIVE_PRICE = "export_negative_price"
EXPORT_NOT_WORTH = "export_not_worth"
EXPORT_RELEASED = "export_released"
EXPORT_GUARD_OFF = "export_guard_off"
EXPORT_PRICE_UNKNOWN = "export_price_unknown"

#: The placeholders a code's sentence fills, by name. A code not listed
#: takes none.
PARAMS: Dict[str, Tuple[str, ...]] = {
    CHARGER_PLAN_WAIT_UNTIL: ("time",),
    CHARGER_PLAN_OVERRIDE_STOP: ("time",),
    CHARGER_PLAN_OVERRIDE_RUN: ("time",),
    BATTERY_FEEDS_CAR: ("floor",),
    BATTERY_CAR_BELOW_FLOOR: ("floor",),
    BATTERY_CAR_LEVEL_KNOWN: ("soc",),
    EXPORT_NOT_WORTH: ("value", "threshold"),
}

#: Every code the code base can set.
ALL_CODES: FrozenSet[str] = frozenset(
    value for name, value in dict(globals()).items()
    if name.isupper()
    and name.split("_", 1)[0] in ("CHARGER", "BATTERY", "LOAD", "EXPORT")
    and isinstance(value, str)
)

#: The catalogue key of a code's sentence.
KEY_PREFIX = "why_reason_"


def catalogue_key(code: str) -> str:
    return f"{KEY_PREFIX}{code}"
