"""Controllable device base classes for surplus-based energy management.

Uniform device abstraction where ALL consumers
are managed through a priority queue with minimum power thresholds.

Device Types:
- SwitchDevice: on/off (hot water relay, smart plugs)
- CurrentControlDevice: variable current (EV chargers)
- SetpointDevice: numerical target (heat pump temp, battery)
"""

from __future__ import annotations

import asyncio
from functools import partial
import logging
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from enum import Enum
from typing import Any, Dict, List, Optional, TYPE_CHECKING, cast
from collections.abc import Callable, Coroutine, Collection

from ..consts.devices import DEFAULT_LOAD_PHASE, names_a_reboot
from ..utils.log_gate import log_on_change
from ..utils.select_option import hand_back_code, listed_option
from ..utils.switch_sense import reads_running, switch_service

if TYPE_CHECKING:
    from ..coordinator.comfort_drift import DriftEstimate
    from homeassistant.helpers.entity_registry import EntityRegistry
    from homeassistant.core import State
    from ..coordinator.energy_rate_deriver import EnergyRateDeriver

# #392: KEBA's failsafe watchdog (and similar device-side timers on other
# chargers) requires periodic *writes* to refresh — reads alone don't
# count. SEM's _set_current dedup used to suppress writes when the
# commanded value hadn't changed, which silently starved the watchdog
# during steady-state charging until the device dropped to fallback and
# charging halted. A same-value re-write at the refresh interval keeps it fed.
#
# The interval is a DEVICE capability, not a global constant: the failsafe
# timeout varies per brand and per user config. The generic default below
# assumed a 300 s KEBA failsafe (heartbeat at 1/5 of it). PROD showed a KEBA
# P30 whose failsafe trips near ~60 s — so a 60 s heartbeat RACES it
# (max_current oscillating 6↔12 A every ~60 s while SEM held 12 A, exporting
# the unused surplus). ``watchdog_refresh_interval_s`` resolves the real
# interval per charger, set comfortably under the shortest common failsafe.
DEFAULT_WRITE_HEARTBEAT_INTERVAL_S = 60.0
# Back-compat alias (older imports / tests reference this name).
WRITE_HEARTBEAT_INTERVAL_S = DEFAULT_WRITE_HEARTBEAT_INTERVAL_S
# Brands whose device-side failsafe can trip under the generic 60 s heartbeat.
# Refresh below the shortest common failsafe timeout so a steady-state command
# can't starve it. KEBA is set BELOW the ~10 s coordinator cycle so a steady
# command is re-asserted EVERY cycle — PROD showed a KEBA P30 reverting to its
# 6 A failsafe current in well under 30 s (offered current oscillating 6↔9/12 A,
# pausing the car to ~120 W), so 30 s still raced it. Per-cycle re-writes outrun
# any failsafe with a timeout ≥ ~1 cycle; a box that reverts sub-cycle is a
# device-side failsafe-config problem SEM cannot out-write.
# (#855 stage 4) Built from the hardware matrix — the one brand registry.
# A brand whose failsafe needs a faster heartbeat declares
# ``domain_token`` + ``watchdog_refresh_s`` on its CHARGERS row; this file
# never learns a new brand again.
from ..consts.hardware_matrix import charger_watchdog_refresh_map

_BRAND_WATCHDOG_REFRESH_S = charger_watchdog_refresh_map()

# #546 — managed-neutralize failsafe timeout. Long enough that the per-cycle
# current writes never let it trip during normal charging (vs the old 30 s that
# the box out-reverted to 6 A → the 6↔9 A flap), short enough that a genuine
# controller-death still lands the car on the charging floor within 10 min.
# Persisted so it overwrites the box's short built-in failsafe.
FAILSAFE_TIMEOUT_S = 600

# #740 — the dead-man's OFF timeout. When SEM STOPS a session, the failsafe
# re-arms with fallback 0 A ("disables the running charging process
# completely" — the documented keba semantics of fallback 0): a masterless,
# rebooting, or disable-defeating box locks itself off within this window
# and STAYS off until SEM's next start sequence re-arms the charging
# failsafe. 10 s is the keba integration's minimum accepted timeout. This
# is the inversion the #546 live test never tried: the watchdog cannot be
# turned off over UDP — so point it at 0 instead of fighting it.
FAILSAFE_OFF_TIMEOUT_S = 10

# #1009 — how long after asking for the dead-man's OFF SEM reads the box's
# failsafe back. Brand integrations poll their box every few seconds; 30 s
# is one honest look, not a heartbeat.
FAILSAFE_READBACK_DELAY_S = 30

# #1163 — a box's own integration may poll it the instant a stop lands, and
# a command arriving in the same moment is dropped without an answer (PROD
# 24.10.2026: 14 of 16 dead-man's OFFs lost). Wait out that burst first,
# and resend while the read-back still shows a non-zero fallback.
DEADMAN_SETTLE_S = 0.5
DEADMAN_MAX_TRIES = 3

#: (#935) How long a teardown will wait on a charger before giving up on it.
#: ``hass.services.async_call`` is unbounded, and a removal that hangs on a
#: stalled integration never completes — HA awaits ``async_remove_entry``
#: holding the entry's setup lock. Handing a box back is best-effort.
_RELEASE_TIMEOUT_S = 15.0

# #553/#545 — the quota-stop margin. Live-proven on the real P30
# (2026-08-08): a target just ABOVE the session counter, written before
# enable, terminates the charge at the target and HOLDS — the box's own
# firmware refusing the car (ten unpoliced minutes of silence). A target
# below the counter is rejected; writes after disable never persist
# (the #553 guard was a silent no-op since it shipped).
QUOTA_STOP_MARGIN_KWH = 0.3

# #782 — the physics bound on one load's energy counter. NOT a rating: a
# device's own ``rated_power`` is a learned estimate and must never overrule
# its meter (#774). This is what any single load on any house circuit could
# draw — a 3×63 A three-phase feed is ~43 kW, so 100 kW is far above every
# real appliance and every plausible measurement error scale. It exists to
# catch counter pathology (a meter that resets to 0 and comes back reads as
# its whole lifetime consumed in one cycle: onkelfu's 15508.51 kWh = 5.6 GW),
# and it is measured against the window the delta actually spans, blind
# seconds included, so a delta bridging an unreadable stretch still books.
_MAX_PLAUSIBLE_LOAD_W = 100_000.0

from ..consts.core import (
    DEFAULT_DEVICE_RATED_POWER,
    DEFAULT_MAX_CHARGING_CURRENT,
    RATED_POWER_HOLD_S,
    SET_POWER_EXCEEDED_MIN_W,
    SET_POWER_EXCEEDED_RATIO,
)
from ..coordinator.units import energy_state_to_kwh, power_state_to_watts
from .held_power import HeldPower
from .setpoint_memo import SetpointMemoMixin

from homeassistant.core import HomeAssistant, callback

_LOGGER = logging.getLogger(__name__)


def resolve_max_current(cfg_get: Callable[..., Any]) -> float:
    """The one place a charger's configured ceiling is resolved (#746).

    Three call sites build a :class:`CurrentControlDevice`'s ``max_current``:
    setup, the late-discovery retry, and the refresh-in-place path. They used
    to each read ``max_charging_current`` with their own literal default —
    **bug class 46**, a value with one source of truth restated at the site
    that uses it — which is how #789's thirteen defaults happened.

    ``ev_max_current`` is the key the decision layer reads (``build_view``,
    ``charge_stability``, ``ev_control``) and, since #746, the key the Max Amps
    slider writes. ``max_charging_current`` is the pre-#746 key: no config-flow
    step and no entity ever wrote it — the dashboard's *add charger* skeleton
    minted it as a literal 32 — so it survives here purely so an upgrade cannot
    move an existing install's ceiling.

    :param cfg_get: a ``dict.get``-shaped accessor, so each caller keeps its
        own charger→fleet fallback chain (``__init__._cfg``, ``_cfg_charger``,
        ``self.config.get``) and only the resolution order lives here.
    """
    for key in ("ev_max_current", "max_charging_current"):
        raw = cfg_get(key, None)
        if raw is None:
            continue
        try:
            val = float(raw)
        except (TypeError, ValueError):
            continue
        # A stored 0 (or a negative) is a charger that can never start, from a
        # value no user typed. Fall through rather than ceiling it at zero.
        if val > 0:
            return val
    return float(DEFAULT_MAX_CHARGING_CURRENT)


class DeviceState(Enum):
    """Device operational state."""
    IDLE = "idle"
    ACTIVE = "active"
    BLOCKED = "blocked"
    ERROR = "error"


class DeviceType(Enum):
    """Device control type."""
    SWITCH = "switch"
    CURRENT_CONTROL = "current_control"
    SETPOINT = "setpoint"
    CLIMATE = "climate"


class DeviceControlMode(Enum):
    """How SEM is allowed to control this device (#49).

    Hierarchy: off < peak_only < surplus
    Each level adds capability on top of the previous.

    - off:            SEM monitors but never controls this device
    - peak_only:      SEM can shed (turn off) to protect peak limit,
                      restores to pre-shed state. Never proactively turns on.
    - surplus:        SEM activates when surplus available, deactivates when
                      surplus drops. Also includes peak protection (shedding).

    Stopping surplus charging at a target (kWh or SOC %) is handled separately
    by the per-charger Max ceiling (``*_max``) of the charge-target range (#245),
    not by a control mode.
    """
    OFF = "off"
    PEAK_ONLY = "peak_only"
    SURPLUS = "surplus"


@dataclass
class DeviceStatus:
    """Current status of a controllable device."""
    state: DeviceState = DeviceState.IDLE
    current_consumption_w: float = 0.0
    allocated_power_w: float = 0.0
    last_activated: Optional[datetime] = None
    last_deactivated: Optional[datetime] = None
    error_message: Optional[str] = None
    activation_count: int = 0


def _names_security_entity(hass: Any, payload: dict[str, Any], *, domain: str = "",
                           service: str = "") -> bool:
    """(#1443, #1460) Does this send reach a security device?

    The load manager's one predicate, :func:`is_security_control`, asked for
    this call: the service DOMAIN (a camera, an alarm panel, a siren, a
    lock) and every entity the payload names. Before
    #1460 this judged only entities, so an SG-Ready service saved as
    ``alarm_control_panel.*`` with no entity went out.

    A lock service is refused for every device, a charger too: no charger
    setting names a lock, so a "cable lock" exception would never fire.
    Never raises: an unreadable registry decides nothing about entities.
    """
    try:
        from ..features.load_device_discovery import (
            is_security_control, is_security_service,
        )
    except Exception:  # noqa: BLE001
        return False
    full = f"{domain}.{service}" if domain else ""
    if full and is_security_service(full):
        return True
    if hass is None:
        return False
    control = {"entity_id": payload.get("entity_id")}
    try:
        return is_security_control(hass, control, chosen=True)
    except Exception:  # noqa: BLE001
        return False


class ControllableDevice(SetpointMemoMixin, ABC):
    """Base class for all controllable devices in the surplus management system.

    Each device has a priority (1=highest, 10=lowest) and a minimum power
    threshold that must be met before the device is activated.

    The surplus controller iterates devices by priority, allocating surplus
    to each device that meets its minimum threshold.
    """

    # set below or by the owner; named here for the type checker
    rated_power: float

    #: (#1460) This device is a car charger: set True only where setup builds
    #: one (``__init__.py``). The send seam asks this ROLE, never the class:
    #: a load driven by amperes (``BandedCurrentLoad``) shares the charger's
    #: class and must still be fenced like any load.
    is_charger: bool = False

    # (#812) The device's own tariff — none set = the house tariff. Set by
    # ``coordinator.device_tariff.apply_tariff`` (heat pump config row, or a
    # device goal); ``_tariff_level`` / ``tariff_inputs`` are stamped each
    # cycle by ``DeviceTariffs.stamp``.
    tariff_rate: float = 0.0
    # (#1380) the device's own climate / water_heater entity whose
    # ``current_temperature`` is its thermometer of last resort; see
    # ``devices/temperature.py``, the one reader. None = it has none.
    own_temperature_entity_id: Optional[str] = None
    tariff_entity: str = ""
    tariff_meter: str = ""
    _tariff_level: Optional[str] = None
    tariff_inputs: Optional[Dict[str, Any]] = None

    @property
    def control_mode(self) -> DeviceControlMode:
        """What SEM may do with this device NOW (#49): the scheduled mode
        while the device's Schedule helper is on (#1020), else the stored
        one. Substituted here, where every reader reads it; the stored mode
        is never written, so a restart, an unavailable helper or a deleted
        one needs no restore."""
        scheduled = self.scheduled_control_mode()
        return scheduled if scheduled is not None else self.stored_control_mode

    @control_mode.setter
    def control_mode(self, mode: DeviceControlMode) -> None:
        """Writers set the STORED mode — the one a schedule hands back."""
        self._control_mode = mode

    @property
    def stored_control_mode(self) -> DeviceControlMode:
        """The mode the user chose, whatever a schedule says now."""
        return cast("DeviceControlMode", self.__dict__.get("_control_mode", DeviceControlMode.PEAK_ONLY))

    def scheduled_control_mode(self) -> Optional[DeviceControlMode]:
        """(#1020) The schedule's mode while its helper is ON, else None.
        A helper that is unavailable, unknown or gone is no schedule."""
        entity = getattr(self, "schedule_entity", "") or ""
        mode = getattr(self, "schedule_mode", "") or ""
        hass = getattr(self, "hass", None)
        if not entity or not mode or hass is None:
            return None
        try:
            state = hass.states.get(entity)
        except Exception:  # noqa: BLE001 — no state machine, no schedule
            return None
        if state is None or state.state != "on":
            return None
        try:
            return DeviceControlMode(mode)
        except ValueError:
            return None

    def __init__(
        self,
        hass: HomeAssistant,
        device_id: str,
        name: str,
        priority: int = 5,
        min_power_threshold: float = 0.0,
        entity_id: Optional[str] = None,
        power_entity_id: Optional[str] = None,
        energy_entity_id: Optional[str] = None,
    ) -> None:
        self.hass = hass
        self.device_id = device_id
        self.name = name
        self.priority = max(1, min(10, priority))
        self.min_power_threshold = min_power_threshold
        self.entity_id = entity_id
        self.power_entity_id = power_entity_id
        # #600 — a kWh-only load device (no power sensor) can supply a
        # TOTAL_INCREASING energy counter; live power is derived from it. A
        # power sensor always wins; the deriver is the fallback. Lazily created.
        self.energy_entity_id = energy_entity_id
        self._energy_deriver: EnergyRateDeriver | None
        self._energy_deriver = None
        self._status = DeviceStatus()
        self._enabled = True
        self._managed_externally = False
        # (#1020) A Schedule helper that sets the mode while it is on —
        # switch loads only (the device registry applies it). Empty = none.
        self.schedule_entity: str = ""
        self.schedule_mode: str = ""
        self.control_mode = DeviceControlMode.PEAK_ONLY  # Default: peak protection only (#49)
        # (#1048) the supply phase it sits on — the phase guard sheds a
        # phase's own loads first. Unknown until the user says.
        self.phase: str = DEFAULT_LOAD_PHASE
        # (#1048) the phase guard's hold, set each cycle by the coordinator:
        # the phase it is held for (None = free). A held load does not
        # start; one the guard took for its phase is also backed off.
        self._phase_hold: Optional[str] = None
        self._phase_shed: bool = False

        # Power-change cooldown
        self._min_power_change_interval: float = 0.0  # seconds, 0 = disabled
        self._last_power_change_time: Optional[datetime] = None

        # Anti-cycling: minimum on/off duration (protects compressors, relays)
        self.min_on_seconds: int = 0   # 0 = disabled. E.g., 300 for heat pump
        self.min_off_seconds: int = 0  # 0 = disabled. E.g., 180 for heat pump
        self._last_activated: Optional[datetime] = None
        self._last_deactivated: Optional[datetime] = None

        # Sustained surplus: require surplus for N seconds before activation
        self.activation_delay_seconds: int = 0  # 0 = activate immediately
        self._surplus_since: Optional[datetime] = None

        # Daily runtime tracking (Feature 2)
        self.daily_min_runtime_sec: int = 0  # 0 = disabled
        # (#620) daily MAXIMUM runtime cap — the device never runs past this in
        # a day (pump wear / waste protection). 0 = uncapped. Persisted +
        # restored (the #559 HIGH-1 was an un-persisted cap lost on restart).
        self.daily_max_runtime_sec: int = 0  # 0 = uncapped
        self._daily_runtime_accumulated_sec: float = 0.0
        self._daily_runtime_last_check: Optional[datetime] = None
        self._daily_runtime_meter_day: Optional[date] = None
        self._offpeak_forced: bool = False

        # (#768) Daily ENERGY, beside the daily runtime and reset with it.
        #
        # Not the surface #559 deleted. That was a daily energy BUDGET —
        # ``daily_max_energy_kwh`` and friends, knobs the device steered
        # against, wired to nothing. This is the opposite direction: what the
        # device actually used, so the energy balance stops absorbing every
        # controlled load into ``home`` (#767). It gates no decision, and the
        # freeze guard in test_559_goal_engine stays green.
        #
        # ``_daily_energy_source`` is the provenance, and it is the point:
        # "counter" and "power" are MEASURED, "rated" is an ESTIMATE that may
        # never be fed back as training data (#755 contract 1), "none" means
        # the device has no consumption signal at all.
        self._daily_energy_kwh: float = 0.0
        self._daily_energy_source: str = "none"
        # Seconds the chosen MEASURED source could not be read. A sensor that
        # is unavailable is not a device drawing zero watts — the gap is
        # recorded rather than silently booked as 0 kWh.
        self._daily_energy_blind_s: float = 0.0
        self._energy_counter_last_kwh: Optional[float] = None
        # (#782) What a counter dropped FROM. The ``delta < 0`` guard re-bases
        # on a drop and
        # then forgets — so a counter that comes back to its lifetime total
        # books that total as one cycle's consumption (onkelfu: 15508.51 kWh,
        # 5.6 GW). Remembering the high-water mark is what tells a RECOVERED
        # counter (nothing was consumed) from a REPLACED one (every delta from
        # zero is real).
        self._energy_counter_pre_reset_kwh: Optional[float] = None
        # When the counter's VALUE last changed — the start of the window the
        # next delta spans. Not "when we last read it": a Shelly that publishes
        # energy once a minute, a cloud meter that publishes hourly, a sensor
        # that was unavailable for half an hour (#755 contract 1) and a restart
        # gap all hand us one delta covering a long window, and every kWh in it
        # is real. ``None`` means the window is unknown (a baseline restored
        # from storage) — and an unknown window is never used to refuse.
        self._energy_counter_last_at: Optional[datetime] = None
        self._energy_last_power_w: Optional[float] = None
        # (#769) What the LAST cycle booked. The running total above answers
        # "how much today"; the ledger needs "how much just now" to file it
        # under a period and a mode. Never persisted — it describes one cycle.
        self._last_cycle_energy_kwh: float = 0.0
        # (#1302) How far back this cycle's kWh can reach, in seconds: the
        # cycle for a power or rated booking, the counter's own step for a
        # counter. None: not known (no move of the counter on record).
        self._last_cycle_energy_window_s: Optional[float] = None
        # (#1302) Has this run read the counter yet, and when SEM last saw
        # its value move up (stored with the baseline).
        self._energy_counter_read_in_run: bool = False
        self._energy_counter_moved_at: Optional[datetime] = None

        # (#620) Battery use, two tiers gated by the existing Buffer + Reserve
        # SoC. Tier 1 (``battery_assist_enabled``) = the "Solar + battery" mode:
        # the battery assists this device above the Buffer SoC when real surplus
        # exists (self-consumption max, mirrors the EV #545) — automatic, no
        # per-cycle drain of stored house energy. Tier 2
        # (``battery_eligible_overnight``) = the opt-in to draw BELOW the buffer,
        # down to the Reserve SoC, when there is no surplus (spends stored house
        # energy at night). Both default off — a bare switch load never touches
        # the battery until the user chooses a battery mode. The allocation that
        # CONSUMES these flags lands in surplus_controller (#620 Phase 2).
        self.battery_assist_enabled: bool = False
        self.battery_eligible_overnight: bool = False
        # (#1021) Wiring, not a choice: this load sits behind the grid
        # operator's ripple relay (CH). While the relay is on, the relay cuts
        # it and SEM stops counting on it. Default off.
        self.behind_operator_relay: bool = False

        # (#559) Goal engine — grounded core. daily_min_runtime_sec (above,
        # pre-#559 "Feature 2") is the only target; solar_only default means
        # a switch load never grid-forces. cheap_hours is kept for the HW/HP
        # off-peak pass. Opt-in (0/empty = disabled); only meaningful in SURPLUS.
        self.top_up_policy: str = "solar_only"         # solar_only | cheap_hours
        # (#559 Phase 3) external completion condition (e.g. car SOC sensor)
        self.stop_entity: str = ""
        self.stop_at: float = 0.0
        # Off-peak force bookkeeping: a cheap-hours force expires at day
        # rollover (the deficit was YESTERDAY's) so it can't re-fill the new
        # day's target from grid overnight.
        self._offpeak_forced_date: Optional[date] = None
        # (#620) Tier-2 overnight battery force marker — SEPARATE from the
        # cheap-hours ``_offpeak_forced`` so the cheap-hours force-expiry (which
        # deactivates at non-cheap tariff) can't kill a battery-overnight run
        # every cycle. Tier 2 expires on its own terms: the Reserve floor, the
        # daily target met, or the day rollover.
        self._batt_overnight_forced: bool = False
        # (#885) Watts the PACK funded for this device on the last
        # surplus walk. Re-measured every cycle by SurplusController;
        # read by the per-charger reservation so a load that is already
        # running keeps its claim on the battery instead of silently
        # handing it to a lower-ranked charger.
        self._tier1_batt_w: float = 0.0
        self._batt_overnight_forced_date: Optional[date] = None

        # (#744) Is ``rated_power`` a MEASUREMENT or a guess? The same
        # provenance question ``_daily_energy_source`` asks above, one
        # attribute further along. A subclass that is HANDED a rating leaves
        # this True; the one that INVENTS a placeholder when it has none
        # (SwitchDevice's 1 kW floor) sets it False. Every learning path is
        # up-only — correct against a measurement, and the reason a 8 W
        # shower light stayed pinned at 1 kW forever when the "rating" it
        # was defending was never measured at all. This is how they tell.
        self.rated_power_measured: bool = True
        # (#1409) Is ``rated_power`` the USER'S OWN number — a settings field
        # or a registration that named one? Then it stands as given: nothing
        # learned from the power sensor raises it and the store keeps no copy.
        # A heat pump set to 2 kW was held at the 6 kW it once had, because
        # that old setting was saved as if it had been measured.
        self.rated_power_given: bool = False
        # (#1409) The level the power sensor HELD well above a given rating,
        # or None. Learning leaves the user's number alone, so this is how
        # SEM says "it draws more than you set" instead. A notice only.
        self.held_above_set_power_w: Optional[float] = None
        # (#1409) Does the start being sent run on spare sun? Set by the one
        # activation choke point just before ``activate``. True by default,
        # so a direct call behaves as before.
        self.start_on_sun: bool = True
        # (#1067) The run of readings ``calibrate_rated_power`` learns from:
        # a level counts once the load has held it, never from one reading.
        self._held_power = HeldPower()

        # Appliance dependencies (#122): device only activates when dependencies are met
        self.depends_on: List[str] = []  # device_ids that must be active
        self.dependency_mode: str = "must_active"  # must_active | must_inactive
        self._controller: Any
        self._controller = None  # set by SurplusController after registration

        # (arc) Ownership + observed-state reconciliation. `_sem_owned` is True
        # while SEM is the reason the load is on (it called activate()). The
        # DeviceReconciler clears it when an external actor (the user, another
        # automation) changed the physical state, so SEM stops fighting a manual
        # on/off and stops crediting runtime to a load it isn't actually driving.
        self._sem_owned: bool = False
        # (#855) Observer mode, carried on the DEVICE so the single
        # hardware seam below can honour it. Set by the coordinator each
        # cycle. Default False: a device nobody told is a device that acts,
        # which is the safe default for the production path — the
        # coordinator is the one that knows, and it always tells.
        self.observer_mode: bool = False
        # The commands the seam WITHHELD this cycle, oldest first. This is
        # the observation surface: it names the exact service and payload
        # that would have gone to the box, which is the thing the old
        # decision-level WOULD could not say (#854 hid an enable here).
        self.withheld_commands: list[Any] = []
        # (#1079) Set each cycle by the coordinator from the user's
        # external-control mode; True = another party steers, SEM yields.
        self.external_yield: bool = False
        self.phase_guard_override: bool = False  # (#1381)
        # (#1381, charger owner S4/S5) who asked for this cycle's writes, and
        # the ledger of what SEM wrote with the state just before. (The
        # hand-back of SEM's own guard stop passes the yield gate by the
        # ``undo`` argument of ``send`` — per call, never a shared flag.)
        self.command_source: str = ""
        self.command_klass: int = 0
        self.command_ledger: list[Any] = []
        self.yielded_commands: list[Any] = []
        self._commanded_claim: bool = False  # backing field, see _sem_commanded
        # Monotonic anchor for the "belief says on but the entity reads off"
        # drift grace window (a transient unavailable/poll gap must not flip us).
        self._observed_off_since: Optional[float] = None
        # Wall-clock cooldown after an external OFF: don't immediately re-activate
        # (respect a possible user turn-off) until it elapses.
        self._external_off_until: Optional[datetime] = None

    @property
    def device_type(self) -> DeviceType:
        """Return the device type."""
        raise NotImplementedError

    @property
    def is_active(self) -> bool:
        """Return True if device is currently consuming power."""
        return self._status.state == DeviceState.ACTIVE

    def _brand_key(self) -> str:
        """Best-effort charger brand token from the configured service /
        entities (e.g. ``keba`` from ``keba.set_current``). Empty when
        unknown."""
        svc = (getattr(self, "charger_service", "") or "").strip().lower()
        if "." in svc:
            brand = svc.split(".", 1)[0]
            if brand:
                return brand
        # Fallback: sniff entity ids / device name for a known brand token.
        blob = " ".join(
            x for x in (
                (getattr(self, "current_entity_id", "") or "").lower(),
                (getattr(self, "charger_service_entity_id", "") or "").lower(),
                (getattr(self, "name", "") or "").lower(),
            ) if x
        )
        for token in _BRAND_WATCHDOG_REFRESH_S:
            if token in blob:
                return token
        return ""

    @property
    def watchdog_refresh_interval_s(self) -> float:
        """Max seconds between identical writes before the charger's
        device-side failsafe watchdog may trip. ``_set_current`` re-writes the
        same value at this cadence to keep the watchdog fed (#392). Brand-aware:
        KEBA's failsafe needs a faster refresh than the generic default.
        (A per-device override was read here that no config ever set; a
        ruflo review, 03.12.2026, removed it.)"""
        return cast(float, _BRAND_WATCHDOG_REFRESH_S.get(
            self._brand_key(), DEFAULT_WRITE_HEARTBEAT_INTERVAL_S,
        ))

    @property
    def is_enabled(self) -> bool:
        """Return True if device is enabled for surplus control."""
        return self._enabled

    @property
    def managed_externally(self) -> bool:
        """When True, SurplusController skips this device (managed by coordinator directly)."""
        return self._managed_externally

    @managed_externally.setter
    def managed_externally(self, value: bool) -> None:
        self._managed_externally = value

    @property
    def status(self) -> DeviceStatus:
        """Return current device status."""
        return self._status

    # --- Power-change cooldown helpers ---

    def _is_power_change_allowed(self) -> bool:
        """Check if enough time has passed since last power change."""
        if self._min_power_change_interval <= 0:
            return True
        if self._last_power_change_time is None:
            return True
        elapsed = (datetime.now() - self._last_power_change_time).total_seconds()
        return elapsed >= self._min_power_change_interval

    def _record_power_change(self) -> None:
        """Record that a power change just occurred."""
        self._last_power_change_time = datetime.now()

    # --- Daily runtime tracking helpers ---

    def update_daily_runtime(self, meter_day: date) -> None:
        """Accumulate runtime if device is active. Called every coordinator cycle."""
        now = datetime.now()

        # Reset on meter day rollover
        if self._daily_runtime_meter_day is not None and meter_day != self._daily_runtime_meter_day:
            _LOGGER.debug(
                "%s: daily runtime reset (%.0fs, %.3f kWh via %s) on meter day rollover",
                self.name, self._daily_runtime_accumulated_sec,
                self._daily_energy_kwh, self._daily_energy_source,
            )
            self._daily_runtime_accumulated_sec = 0.0
            self._daily_runtime_last_check = now
            # (#768) The day's energy goes with the day's runtime. The counter
            # BASELINE deliberately survives: re-reading it would book the
            # whole lifetime total into the first cycle of the new day.
            self._daily_energy_kwh = 0.0
            self._daily_energy_blind_s = 0.0
            # (#769) The rollover cycle re-anchors ``_daily_runtime_last_check``
            # to now, so ``elapsed`` is 0 and the accrual below never runs — the
            # previous cycle's increment would otherwise survive the day change
            # and be filed a second time, under the new day.
            self._last_cycle_energy_kwh = 0.0
        self._daily_runtime_meter_day = meter_day

        # Don't accumulate the daily solar budget when SEM isn't managing the
        # device (Off): a device switched to Off while running would otherwise
        # keep counting minutes it no longer owns (#559 alex "Issue 6").
        from ..features.device_axes import device_mode_permits
        _managed = device_mode_permits(self)
        # (arc Phase 4) Credit runtime on OBSERVED reality, not just belief: a
        # load whose entity reads OFF isn't running, even while the reconciler's
        # 45s drift grace hasn't corrected the belief yet. Unobservable (None —
        # no control entity / entity unavailable) falls back to belief, so
        # devices without a readable entity behave exactly as before.
        _really_on = self.is_active and self.observed_on() is not False
        elapsed = 0.0
        if self._daily_runtime_last_check is not None:
            _e = (now - self._daily_runtime_last_check).total_seconds()
            if 0 < _e <= 120:  # ignore jumps > 120s (restart recovery)
                elapsed = _e
        if elapsed and _really_on and _managed:
            self._daily_runtime_accumulated_sec += elapsed

        # (#768) Energy accrues on the SAME tick and the same elapsed window,
        # but under different gates: runtime answers "did SEM run it", energy
        # answers "what left the house". A device switched to Off, or running
        # on its own thermostat, still consumes — and the balance wants that.
        if elapsed:
            self._accrue_daily_energy(elapsed, _really_on)

        if self.is_active:
            self.calibrate_rated_power()
        else:
            self._held_power.reset()     # (#1067) a hold is one unbroken run

        self._daily_runtime_last_check = now

    def _accrue_daily_energy(self, elapsed_s: float, really_on: bool) -> None:
        """(#768) Book this cycle's energy, and say where the number came from.

        A fixed order, best evidence first:

        1. the energy counter's delta — MEASURED, and the meter's OWN integral
        2. the power sensor, integrated over the cycle — MEASURED, but our
           integral of someone else's instant
        3. ``rated_power`` × runtime — an ESTIMATE, flagged as one and never
           usable as training data (#755 contract 1)

        Note this ranking is the REVERSE of ``observed_power_w``'s, on purpose:
        asked for POWER the sensor is direct and the counter derived; asked for
        ENERGY the counter is direct and the power sensor derived.

        Sources 1 and 2 accrue regardless of ``control_mode`` and of whether SEM
        believes the device is running: the energy balance wants what left the
        house, not what SEM ordered. Only the estimate is gated on the device
        actually being on — there is nothing to estimate from otherwise.
        """
        # (#769) Every cycle starts owing nothing. Whatever gets booked below
        # is also this cycle's INCREMENT, which is what the ledger files under
        # a period and an attribution bucket. A cycle that books nothing leaves
        # this at 0.0 — and a nothing is not a zero measurement, which is why
        # the blind seconds are counted separately.
        self._last_cycle_energy_kwh = 0.0
        self._last_cycle_energy_window_s = elapsed_s

        if self.hass and self.energy_entity_id:
            read_before = self._energy_counter_read_in_run
            self._accrue_from_counter(elapsed_s)
            if self._last_cycle_energy_kwh > 0:
                # (#1302) The counter moved up now. At a first read it moved
                # at some time SEM did not see.
                self._energy_counter_moved_at = (
                    datetime.now() if read_before else None)
            return
        if self.hass and self.power_entity_id:
            self._accrue_from_power(elapsed_s)
            return

        rated = getattr(self, "rated_power", None) or 0.0
        if rated <= 0:
            # No counter, no power sensor, no plate rating: the device has no
            # consumption signal at all. Say so rather than book a zero.
            self._daily_energy_source = "none"
            return
        self._daily_energy_source = "rated"
        if really_on:
            self._book_energy(rated * elapsed_s / 3_600_000.0)

    def _book_energy(self, kwh: float) -> None:
        """(#769) The one place energy lands on a device.

        Two numbers, one write: the day's running total and this cycle's
        increment. They are written together so they cannot disagree — a
        second accrual path that updated only one of them is exactly the
        kind of quiet divergence #767 exists to end.
        """
        self._daily_energy_kwh += kwh
        self._last_cycle_energy_kwh += kwh

    def _accrue_from_counter(self, elapsed_s: float) -> None:
        """The counter delta. Unit-normalized (#641/#708: a Wh counter read raw
        books 1000x)."""
        kwh = energy_state_to_kwh(self.hass.states.get(cast(str, self.energy_entity_id)))
        if kwh is None:
            # #755 contract 1 — a sensor that can't be read is not a device
            # drawing zero watts. Record the blindness; book nothing. The
            # window start is deliberately NOT moved: the delta that eventually
            # arrives spans this gap and carries its energy.
            self._daily_energy_blind_s += elapsed_s
            return

        self._daily_energy_source = "counter"
        last = self._energy_counter_last_kwh
        self._energy_counter_last_kwh = kwh
        now = datetime.now()
        # The window this delta spans — since the value last CHANGED, so a
        # counter that publishes once an hour is measured over its hour and a
        # blind stretch is inside the window, not outside it. ``None`` when the
        # baseline came from storage: unknown, and never used to refuse.
        window_s: Optional[float] = None
        if self._energy_counter_last_at is not None:
            _w = (now - self._energy_counter_last_at).total_seconds()
            window_s = _w if _w > 0 else None
        # (#1302) How far back THIS step reaches: to the counter's last move
        # UP that SEM saw — a whole-kWh counter's first step after midnight is
        # partly the evening before. The time is stored with the baseline, so
        # a restart keeps it. With no move on record, a step at the first
        # read of a run is the cycle's (booked now: a lifetime counter read as
        # a day shows there), and a later one reaches back to a move nobody
        # saw: unknown. A move is a step that booked energy (a drop and its
        # recovery are none) — see ``_accrue_daily_energy``.
        moved = self._energy_counter_moved_at
        if moved is not None:
            _m = (now - moved).total_seconds()
            self._last_cycle_energy_window_s = _m if _m > 0 else None
        elif self._energy_counter_read_in_run:
            self._last_cycle_energy_window_s = None
        self._energy_counter_read_in_run = True
        if last is None or kwh != last:
            self._energy_counter_last_at = now
        if last is None:
            return  # first read of the day/session: a baseline, not a delta
        delta = kwh - last
        if delta < 0:
            # A TOTAL_INCREASING counter that went backwards rebooted; it has
            # not un-consumed its lifetime energy. Re-baseline (done above),
            # book nothing — and remember what it fell FROM, so a counter that
            # comes back is not mistaken for a device that consumed its whole
            # lifetime in one cycle (#782).
            self._energy_counter_pre_reset_kwh = max(
                self._energy_counter_pre_reset_kwh or 0.0, last
            )
            _LOGGER.debug(
                "%s: energy counter %s went backwards (%.3f -> %.3f kWh) — "
                "re-baselined, no energy booked",
                self.name, self.energy_entity_id, last, kwh,
            )
            return
        # (#782) The one bound on a delta: what the window could physically
        # deliver. This is NOT the #774 error — ``rated_power`` is an estimate
        # about THIS device and must never overrule its meter, so it is not
        # consulted. ``_MAX_PLAUSIBLE_LOAD_W`` is a bound on any single load on
        # any house circuit, set far above every real appliance, and the window
        # is the one the delta actually spans (blind seconds included). So it
        # catches counter pathology and nothing else.
        #
        # An unknown window (``None``: the baseline came back from storage
        # across a restart, so nothing says how long ago it was read) never
        # refuses. Booking that delta is the deliberate behaviour — the restart
        # gap's energy is restored by design (``_restore_device_energy``).
        if (
            window_s is None
            or delta <= _MAX_PLAUSIBLE_LOAD_W * window_s / 3_600_000.0
        ):
            if (
                self._energy_counter_pre_reset_kwh is not None
                and kwh >= self._energy_counter_pre_reset_kwh
            ):
                # The counter climbed honestly back past its old high-water
                # mark; there is nothing left to disambiguate.
                self._energy_counter_pre_reset_kwh = None
            self._book_energy(delta)
            return

        pre_reset = self._energy_counter_pre_reset_kwh
        if pre_reset is not None and kwh >= pre_reset:
            # The counter RECOVERED — it is back at (or past) where it fell
            # from. Nothing between the two readings was consumed twice; only
            # what it gained over the old mark is real, and the window it had
            # to gain it in is the whole outage: the counter's value did not
            # change while it read zero, so the window start is still the drop.
            recovered = kwh - pre_reset
            self._energy_counter_pre_reset_kwh = None
            if recovered <= 0.0005:
                # back at the value it fell from: nothing was booked, and
                # nothing was reset. Said at debug, not as a warning.
                _LOGGER.debug(
                    "%s: energy counter %s recovered to %.3f kWh after an "
                    "outage of %.0f s — same value, nothing booked",
                    self.name, self.energy_entity_id, kwh, window_s,
                )
                self._book_energy(recovered)
                return
            if recovered <= _MAX_PLAUSIBLE_LOAD_W * window_s / 3_600_000.0:
                _LOGGER.warning(
                    "%s: energy counter %s recovered to %.3f kWh after a reset "
                    "from %.3f — booking %.3f kWh consumed across the %.0f s "
                    "outage, not the whole reading",
                    self.name, self.energy_entity_id, kwh, pre_reset,
                    recovered, window_s,
                )
                self._book_energy(recovered)
                return
            _LOGGER.warning(
                "%s: energy counter %s recovered to %.3f kWh after a reset "
                "from %.3f — the %.3f kWh gain is more than %.0f s could "
                "deliver; booking nothing and counting the window blind",
                self.name, self.energy_entity_id, kwh, pre_reset,
                recovered, window_s,
            )
            self._daily_energy_blind_s += elapsed_s
            return

        _LOGGER.warning(
            "%s: energy counter %s jumped %.3f kWh in %.0f s — no window could "
            "deliver that (%.0f W); re-baselined at %.3f, booking nothing and "
            "counting the window blind",
            self.name, self.energy_entity_id, delta, window_s,
            delta * 3_600_000.0 / window_s, kwh,
        )
        self._daily_energy_blind_s += elapsed_s

    def _accrue_from_power(self, elapsed_s: float) -> None:
        """Trapezoid the power sensor over the cycle."""
        watts = power_state_to_watts(self.hass.states.get(cast(str, self.power_entity_id)))
        if watts is None:
            self._daily_energy_blind_s += elapsed_s
            self._energy_last_power_w = None  # don't bridge across the gap
            return

        self._daily_energy_source = "power"
        previous = self._energy_last_power_w
        self._energy_last_power_w = watts
        mean_w = watts if previous is None else (previous + watts) / 2.0
        self._book_energy(mean_w * elapsed_s / 3_600_000.0)

    @property
    def daily_energy_kwh(self) -> float:
        """(#768) Energy this device consumed today, in kWh."""
        return self._daily_energy_kwh

    @property
    def daily_energy_source(self) -> str:
        """Where ``daily_energy_kwh`` came from: counter / power / rated / none."""
        return self._daily_energy_source

    @property
    def daily_energy_blind_s(self) -> float:
        """Seconds today the chosen measured source could not be read."""
        return self._daily_energy_blind_s

    @property
    def daily_energy_is_measured(self) -> bool:
        """True only when a meter produced the number. ``rated`` is an estimate
        and must never be fed back as a measurement (#755 contract 1)."""
        return self._daily_energy_source in ("counter", "power")

    @property
    def last_cycle_energy_kwh(self) -> float:
        """(#769) What THIS cycle booked, in kWh.

        ``daily_energy_kwh`` is a running total and cannot be filed; the
        ledger needs the delta, so it can put it under a period and — where
        the device names one — an attribution bucket.
        """
        return self._last_cycle_energy_kwh

    @property
    def last_cycle_energy_window_s(self) -> Optional[float]:
        """(#1302) Seconds back THIS cycle's kWh can reach; None: unknown."""
        return self._last_cycle_energy_window_s

    @property
    def energy_split_label(self) -> Optional[str]:
        """(#769) The bucket this cycle's energy belongs to, or None.

        A device that has modes worth telling apart names them here and the
        ledger keeps a sub-total per name beside the device total. The heat
        pump uses its SG-Ready state, which is what makes "energy SEM shifted"
        separable from "energy the pump would have used anyway". Ordinary
        loads have nothing to split and return None.
        """
        return None

    def observed_power_w(self) -> Optional[float]:
        """#600 — the device's live consumption in W: the power sensor if
        present and readable, else derived from an energy (kWh) counter, else
        None. A power sensor ALWAYS wins; the energy deriver is the fallback for
        kWh-only devices (e.g. Viessmann ViCare yearly counter)."""
        # #641 — this read did NO unit conversion at all. A heat-pump or
        # pool-pump power sensor reporting kW taught ``calibrate_rated_power`` a
        # ~3 W rated power, which collapses the activation threshold and makes
        # runtime-on-solar credit and shed decisions garbage, silently.
        if self.hass and self.power_entity_id:
            watts = power_state_to_watts(self.hass.states.get(self.power_entity_id))
            if watts is not None:
                return watts
        if self.hass and self.energy_entity_id:
            # Same gap on the energy side: a raw float went into
            # ``EnergyRateDeriver`` with no unit check, so a Wh counter derived
            # a 1000x power.
            energy = energy_state_to_kwh(self.hass.states.get(self.energy_entity_id))
            if self._energy_deriver is None:
                from ..coordinator.energy_rate_deriver import EnergyRateDeriver
                self._energy_deriver = EnergyRateDeriver()
            rated = getattr(self, "rated_power", None)
            cap = rated * 2 if rated else None
            return cast("Optional[float]", self._energy_deriver.update(energy, time.monotonic(), max_power_w=cap))
        return None

    def calibrate_rated_power(self, now: Optional[float] = None) -> None:
        """(#559/#576) Learn the device's real draw from its power sensor.

        Runs every cycle while the device is ON: if the sensor HELD a larger
        draw than the current ``rated_power`` for ``RATED_POWER_HOLD_S``
        (#1067 — one reading is a start peak, not a draw), adopt it as both
        the rated power and the surplus-activation threshold. ``now`` is a
        monotonic time, for tests. Promoted from
        ``SwitchDevice`` to the base (#576) so EVERY device type — switch,
        heat pump, climate — "sees where it goes", not just switches.

        #600 — reads via ``observed_power_w`` so a kWh-only device (energy
        counter, no power sensor) still calibrates from its derived power.
        No-op for devices without any consumption signal or a ``rated_power``
        (e.g. the modulating EV, which measures draw its own way)."""
        rated = getattr(self, "rated_power", None)
        if rated is None or not self.hass or not self.is_active:
            self._held_power.reset()
            return
        # (#744) CALIBRATION ONLY FROM A REAL POWER SENSOR. The energy
        # deriver is a display/runtime-credit estimate: a 0.01 kWh tick
        # over a short window reads as ~1 kW instant, and feeding that to
        # this up-only ratchet climbed a 24 W load to 1 kW geometrically
        # (the deriver's cap is 2x rated and re-bases on every adoption).
        # An estimate must never teach the model — the #743/#753 class.
        if not self.power_entity_id:
            return
        observed = self.observed_power_w()
        if observed is None:
            return
        # (#1067) The up-only ratchet below keeps the highest number it is
        # ever shown, so it must only be shown levels the load HELD. Fed raw
        # readings, a compressor start (a 200 W dehumidifier reading ~1.4 kW
        # for a moment) became the rating for life, and SEM then waited for
        # 1.4 kW of surplus before it would switch the load on.
        held = self._held_power.add(
            time.monotonic() if now is None else now, observed)
        if held is None:
            return
        if getattr(self, "rated_power_given", False) is True:
            # (#1409) The user's number stands. A level held well above it
            # is remembered for a notice; the rating does not move.
            if (
                held >= self.rated_power * SET_POWER_EXCEEDED_RATIO
                and held - self.rated_power >= SET_POWER_EXCEEDED_MIN_W
                and held > (self.held_above_set_power_w or 0.0)
            ):
                self.held_above_set_power_w = held
            return
        # (#744) The up-only ratchet defends a MEASURED peak. It must not
        # defend an invented one: while ``rated_power`` is still the 1 kW
        # placeholder, the first real level REPLACES it — downward too.
        # That is the whole of Azlinon's "nothing below 1 kW": a 8 W bulb
        # could never argue its way past a number nobody had measured.
        first_real = not self.rated_power_measured and held > 0
        if first_real or held > self.rated_power:
            _LOGGER.info(
                "%s: calibrated rated_power %.0fW -> %.0fW from %s "
                "(held %.0f s)",
                self.name, self.rated_power, held,
                self.power_entity_id or self.energy_entity_id,
                RATED_POWER_HOLD_S,
            )
            self.rated_power = held
            self.min_power_threshold = held
            self.rated_power_measured = True

    @property
    def remaining_daily_runtime_sec(self) -> float:
        """Seconds of runtime still needed to meet daily target."""
        return max(0, self.daily_min_runtime_sec - self._daily_runtime_accumulated_sec)

    @property
    def daily_max_runtime_reached(self) -> bool:
        """(#620) True when the device has hit its daily MAXIMUM runtime cap —
        it must not run again today. 0 = uncapped (never reached). The
        allocation passes exclude a capped device for the rest of the day."""
        if self.daily_max_runtime_sec <= 0:
            return False
        return self._daily_runtime_accumulated_sec >= self.daily_max_runtime_sec

    @property
    def has_runtime_deficit(self) -> bool:
        """Runtime target not yet met — **independent of whether the device is
        currently active**. This is the deficit that drives the overnight-battery
        and cheap-grid intents in the desired-state model: those sources must
        KEEP a running load on until the deficit closes, so they can't use the
        ``not is_active`` gate that ``needs_offpeak_activation`` carries."""
        if self.daily_min_runtime_sec <= 0:
            return False
        if not self._enabled:
            return False
        if self.daily_max_runtime_reached:  # (#620) cap overrides the deficit
            return False
        return self.remaining_daily_runtime_sec > 0

    @property
    def needs_offpeak_activation(self) -> bool:
        """True if device has a runtime deficit, is enabled, and not already
        active. The activation-side view of ``has_runtime_deficit``."""
        return self.has_runtime_deficit and not self.is_active

    @property
    def runs_without_surplus(self) -> bool:
        """(#1121) A run the device started for its own reason and ends
        itself — it needs no sun, so a deficit must not stop it. Peak and
        phase sheds still do. None by default."""
        return False

    # --- (#559) goal engine — grounded core (runtime target + stop condition) ---

    @property
    def daily_targets_met(self) -> bool:
        """Runtime minimum target achieved. No target configured = False —
        the stop condition is an independent gate, not a target.

        (#688) This is a FLOOR, not a stop. True means the PAID sources
        (battery assist, overnight battery drain, cheap-grid top-up) have
        nothing left to guarantee and stand down — free solar surplus may
        carry the load on up to ``daily_max_runtime_sec``, which is the only
        hard stop. Mirrors the EV floor/ceiling contract (#245). Do not
        re-wire this as a deactivation gate: that made any Max above the Min
        unreachable by construction.
        """
        if self.daily_min_runtime_sec <= 0:
            return False
        return self._daily_runtime_accumulated_sec >= self.daily_min_runtime_sec

    @property
    def stop_condition_met(self) -> bool:
        """(#559 Phase 3) external completion condition — e.g. the car's SOC
        sensor reached the target %. Unavailable sensor = condition NOT met
        (the surplus/target bounds still limit the device)."""
        if not self.stop_entity or self.stop_at <= 0 or not self.hass:
            return False
        state = self.hass.states.get(self.stop_entity)
        if not state or state.state in ("unknown", "unavailable", None):
            return False
        try:
            return finite_float(state.state) >= self.stop_at
        except (ValueError, TypeError):
            return False

    def enable(self) -> None:
        """Enable device for surplus control."""
        self._enabled = True

    def disable(self) -> None:
        """Disable device from surplus control."""
        self._enabled = False

    async def send(self, domain: str, service: str,
                   data: dict[str, Any] | None = None, *, why: str = "",
                   undo: bool = False) -> bool:
        """(#855) THE SINGLE HARDWARE SEAM for a charger.

        Every command SEM sends to a charger goes through here — the stop,
        the start, the current write, the failsafe, the energy register.
        Nothing else in the charger path may call
        ``hass.services.async_call``; ``tests/test_855_one_seam.py`` pins
        that.

        Rule, 29.08.2026, on what the arc is for:

            "the 2nd layer has one communication string to the 3rd layer
             for ev charger ... and the observation should not be a matter
             any more, more a matter of get the work done."

        SEM already had this shape for loads — ``reconcile_load``, whose
        docstring says the prize out loud: *"a clean layer cut makes
        [observer mode] a one-line branch in the actuator"*. Chargers never
        got it, and the cost was concrete:

        * **#854** — a brand's "stop" was a current write + an energy
          target + an ENABLE: a start wearing a stop's name, ~1 kWh into the
          car on every plug-in against a zero ask. INVISIBLE in observer
          mode, because the old cut sat ABOVE the adapter and reported the
          decision ("WOULD IDLE") while the enable happened below it.
        * **#804** — phase switching could not be exercised on the rig.
        * **#852** — a reporter's stop could not be reproduced there.

        Each ended in "turn observer off", which on shared hardware means
        commanding somebody's real car charger.

        With the cut HERE, observer mode runs the whole decision and brand
        path and withholds only the send — recording exactly what it
        withheld. Returns True when the command actually went to hardware.
        """
        payload = dict(data or {})
        # (#1443, #1460) A camera, an alarm panel, a siren or a lock is never
        # written by SEM, whoever configured the entity (a heat-pump relay
        # field saved before the options flow checked it): by the service
        # domain and by every entity named, the load manager's one rule.
        _is_charger = getattr(self, "is_charger", False) is True
        if _names_security_entity(
                getattr(self, "hass", None), payload,
                domain=domain, service=service):
            log_on_change(
                _LOGGER, f"security:send:{getattr(self, 'device_id', '')}:{domain}.{service}",
                logging.WARNING,
                "SEM will not send %s.%s to a security device (#1443)",
                domain, service)
            return False
        # (#1381 S7, #1460) A charger is written by the charger owner only.
        # The load manager fenced its own rows; a surplus load writes here,
        # so the same claimed set is asked here for every device that is not
        # a charger.
        if not _is_charger:
            from ..features.load_management import (
                charger_fenced_targets, charger_owned,
            )
            hit = charger_fenced_targets(
                charger_owned(getattr(self, "hass", None)), domain, service,
                payload)
            if hit:
                log_on_change(
                    _LOGGER, f"charger-fence:send:{getattr(self, 'device_id', '')}",
                    logging.WARNING,
                    "SEM will not send %s.%s to %s: a charger owns it (#1381)",
                    domain, service, ", ".join(hit))
                return False
        # (#1039) A select takes the option it LISTS, never the label HA
        # shows for it (``max_charge``, not "Max charge"). Mapped here, before
        # the observer record, so what SEM WOULD send is what it would send.
        if (service == "select_option" and domain in ("select", "input_select")
                and "option" in payload):
            payload["option"] = listed_option(
                getattr(self, "hass", None), payload.get("entity_id"),
                payload["option"])
        # (#1079) Another party steers this device and the user said SEM
        # yields: nothing goes out. The failsafe arming is the one
        # exception (2.3.0 review: confirmed deliberate, pinned by
        # tests/test_1079_external_control.py — do not close it) — it does not steer, it keeps the box's own safety net
        # set, and withholding it would let that net lapse. A device nobody
        # told is a device that acts (same default as observer_mode).
        # (#1381) The phase guard's own stop is the one write that goes
        # out anyway: the fuse comes first. Stamped per cycle by actuate.
        if (getattr(self, "external_yield", False) is True
                and getattr(self, "phase_guard_override", False) is not True
                and not undo
                and service != "set_failsafe"):
            if not hasattr(self, "yielded_commands"):
                self.yielded_commands = []
            self.yielded_commands.append(
                {"service": f"{domain}.{service}", "data": payload,
                 "why": why or "-"})
            del self.yielded_commands[:-20]
            log_on_change(
                _LOGGER, f"yield:send:{self.device_id}:{domain}.{service}",
                logging.INFO,
                "YIELD · %s is steered by another party, SEM withholds %s.%s%s",
                self.name, domain, service, f" — {why}" if why else "",
            )
            return False
        # getattr, not attribute access: devices built without __init__
        # (test fixtures, legacy construction paths) must still SEND. The
        # documented default is False — "a device nobody told is a device
        # that acts" — and a missing field means nobody told it.
        if getattr(self, "observer_mode", False):
            if not hasattr(self, "withheld_commands"):
                self.withheld_commands = []
            self.withheld_commands.append(
                {"service": f"{domain}.{service}", "data": payload,
                 "why": why or "-"})
            # Transition-gated so a steady state is not a stream of
            # identical lines (#762) — a WOULD that has not changed is not
            # news, and the surface above carries the current truth anyway.
            log_on_change(
                _LOGGER, f"observer:send:{self.device_id}:{domain}.{service}",
                logging.INFO,
                "OBSERVER · %s WOULD send %s.%s %s%s",
                self.name, domain, service, payload,
                f" — {why}" if why else "",
            )
            return False
        # (#1381, charger owner S4) The ledger: what SEM wrote, who asked,
        # and the entity's state just before — so a write SEM must hand back
        # (its guard stop of a charger another party steers) can be undone
        # exactly, and nothing else is ever guessed.
        # Prepared before (the prior state is read before the write) and
        # committed only after the write returned: a write that raised was
        # not made, so it is never owed.
        entry = prepare_command(self, domain, service, payload, undo=undo)
        # The one place in the charger path that really talks to HA.
        await self.hass.services.async_call(
            domain, service, payload, blocking=True)
        commit_command(self, entry)
        return True

    #: (#1381) entries kept in the in-memory ledger per device
    LEDGER_KEEP = 40

    def take_owed(self) -> list[Any]:
        """(#1381) The ledger entries SEM owes back, removed from the owed
        set (they stay in the ledger as history)."""
        out = []
        for entry in getattr(self, "command_ledger", None) or []:
            if isinstance(entry, dict) and entry.get("owed"):
                out.append(dict(entry))
                entry["owed"] = False
        return out

    def _refuse_start(self, path: str, why: str) -> float:
        """(arch audit 3A) A start ``activate()`` refuses — never in silence.

        Vacation, a tank at its target and an unsafe temperature are LAYER-1
        reasons (``compute_load_intent`` stops for them with a reason code),
        so a refusal here means layer 1 let a start through it should not
        have. It is kept as a guard, and it says so once per cause."""
        self._last_activation_path = path
        log_on_change(
            _LOGGER, f"refused_start:{getattr(self, 'device_id', '?')}",
            logging.WARNING,
            "%s refused a start layer 1 allowed (%s): %s",
            getattr(self, "name", "load"), path, why)
        return 0.0

    @abstractmethod
    async def activate(self, available_watts: float) -> float:
        """Activate device with available surplus power.

        Args:
            available_watts: Power available for this device.

        Returns:
            Actual power consumed by the device (W).
        """

    @abstractmethod
    async def deactivate(self) -> None:
        """Deactivate the device."""

    @abstractmethod
    async def adjust_power(self, available_watts: float) -> float:
        """Adjust device power level (for variable-power devices).

        Args:
            available_watts: New power available for this device.

        Returns:
            Actual power consumed after adjustment (W).
        """

    def can_activate(self) -> bool:
        """Check if device can be activated (respects dependencies, min_off, activation_delay)."""
        # (#1048) a phase over its limit, or not yet recovered: a fuse
        # outranks surplus, schedules and the cheap hours alike
        if isinstance(self._phase_hold, str):
            return False
        # (#620) daily maximum cap — a capped-out device never re-activates
        # today. Gated first: it overrides surplus, off-peak and deadline
        # passes alike (the cap is a hard "done for today").
        if self.daily_max_runtime_reached:
            return False
        # Dependency check (#122): all depends_on devices must be in required state
        if not self._check_dependencies():
            return False
        # (arc) Respect a recent EXTERNAL off — if the user (or another
        # automation) just turned this load off, don't immediately turn it back
        # on and fight them. The DeviceReconciler sets this window when it sees
        # a SEM-active load go off at the entity.
        if self._external_off_until and datetime.now() < self._external_off_until:
            return False
        if self.min_off_seconds > 0 and self._last_deactivated:
            elapsed = (datetime.now() - self._last_deactivated).total_seconds()
            if elapsed < self.min_off_seconds:
                return False
        # Sustained surplus check: surplus must persist for activation_delay_seconds
        if self.activation_delay_seconds > 0:
            if self._surplus_since is None:
                self._surplus_since = datetime.now()
                return False
            elapsed = (datetime.now() - self._surplus_since).total_seconds()
            if elapsed < self.activation_delay_seconds:
                return False
        return True

    def _check_dependencies(self) -> bool:
        """Check if all dependency constraints are satisfied (#122)."""
        if not self.depends_on or not self._controller:
            return True
        for dep_id in self.depends_on:
            dep_device = self._controller.get_device(dep_id)
            if dep_device is None:
                continue  # Unknown device — don't block
            dep_active = dep_device.status.state == DeviceState.ACTIVE
            if self.dependency_mode == "must_active" and not dep_active:
                return False
            if self.dependency_mode == "must_inactive" and dep_active:
                return False
        return True

    @property
    def blocked_by_dependency(self) -> Optional[str]:
        """Return the device_id blocking this device, or None if not blocked."""
        if not self.depends_on or not self._controller:
            return None
        for dep_id in self.depends_on:
            dep_device = self._controller.get_device(dep_id)
            if dep_device is None:
                continue
            dep_active = dep_device.status.state == DeviceState.ACTIVE
            if self.dependency_mode == "must_active" and not dep_active:
                return dep_id
            if self.dependency_mode == "must_inactive" and dep_active:
                return dep_id
        return None

    @property
    def locked_by_operator(self) -> bool:
        """(#1021) Behind the operator's ripple relay and the relay is on.

        The relay cuts the power itself; SEM only stops counting on the
        load: not planned, not started, not judged."""
        if not getattr(self, "behind_operator_relay", False):
            return False
        sig = getattr(self._controller, "shed_signal", None) if self._controller else None
        return bool(sig is not None and getattr(sig, "active", False))

    def reset_surplus_timer(self) -> None:
        """Reset surplus timer when surplus drops below device threshold."""
        self._surplus_since = None

    def can_deactivate(self) -> bool:
        """Check if device can be deactivated (respects min_on_seconds)."""
        if self.min_on_seconds > 0 and self._last_activated:
            elapsed = (datetime.now() - self._last_activated).total_seconds()
            if elapsed < self.min_on_seconds:
                return False
        return True

    @property
    def _sem_commanded(self) -> bool:
        """(#847) Did SEM issue the ON itself, as opposed to adopting one?

        ``_sem_owned`` answers "is this load SEM's to manage" — and adoption
        makes it True for a load SEM merely SAW running (so goal gates can
        stop it). That is the right answer for gates and the wrong one for
        the mode-Off release, which ACTUATES: switching off a load the user
        started is #847's reported harm, and stranding one SEM started is
        the class-17 bug on the other side. This flag separates them.

        It is a property, not a second stored bool, because a flag that must
        stay in sync with another is bug class 18 waiting to happen (set in
        one pass, leaks because another pass didn't clear it). Ownership is
        released in five places; making the claim SUBORDINATE means every
        one of them clears this too, by construction — commanded ⊆ owned.
        A stale True can therefore never outlive the ownership it describes
        and mistake a user's own load for SEM's.
        """
        return self._commanded_claim and self._sem_owned

    @_sem_commanded.setter
    def _sem_commanded(self, value: bool) -> None:
        self._commanded_claim = bool(value)

    def record_activated(self) -> None:
        """Record activation timestamp for anti-cycling."""
        self._last_activated = datetime.now()
        # (arc) SEM turned this on → SEM owns the on-state.
        self._sem_owned = True
        # (#847) COMMANDED, not merely adopted: SEM issued the write,
        # so opt-out (mode Off) may undo it. An adopted claim never
        # earns this flag - SEM must not actuate what it did not start.
        self._sem_commanded = True
        self._observed_off_since = None

    def _adopt_ownership(self) -> bool:
        """(#779) The one writer for a claim SEM did not earn by acting.

        ``record_activated`` is the other, and it needs no gate: SEM issued
        the command, so it owns the result by construction. Everything else
        that sets ``_sem_owned = True`` is *adopting an observation* — a
        switch that is on, which cannot by itself answer "did SEM start
        this?". Three paths do that (the one-shot at registration for
        switches and for climate, and #766's per-cycle twin), each carried
        the mode gate separately, and the third was written without it. That
        was #779: under Mode = Off the claim was a fabrication, and
        ``compute_load_intent``'s class-17 release — built to let go of a
        load SEM really *was* driving — read it and switched the user's
        dishwasher off every cycle he turned it back on.

        So the gate lives here, once. Adoption of the BELIEF stays the
        caller's business and happens at every mode (Off is monitoring, and
        monitoring means the books stay honest); only the claim is gated.
        Returns what was claimed, for the caller's log line.
        """
        owned = self.control_mode == DeviceControlMode.SURPLUS
        self._sem_owned = owned
        # (#847) adopted != commanded: goal gates may stop this load,
        # but the mode-Off release must leave it as the user has it.
        self._sem_commanded = False
        return owned

    # (#914) How long a restart adoption may wait for an entity whose
    # integration is still loading. HA's own startup settles well inside it.
    BOOT_ADOPTION_WINDOW_S: float = 600.0

    def _boot_adoption_window_open(self) -> bool:
        """(#914) Is this lifetime's one restart adoption still undecided?

        Opens on the first call — the registration — and stays open while
        the entity cannot be read yet, for at most ``BOOT_ADOPTION_WINDOW_S``.
        An entity dark for longer is no evidence of anything SEM left behind:
        the window closes unread, and SEM never claims what it sees start
        later (a relay the user's own automation put in BOOST, a setpoint
        set by hand).
        """
        if not getattr(self, "_boot_adoption_pending", False):
            return False
        now = time.monotonic()
        until = getattr(self, "_boot_adoption_until", None)
        if until is None:
            self._boot_adoption_until = until = now + self.BOOT_ADOPTION_WINDOW_S
        if now > until:
            self._boot_adoption_pending = False
            _LOGGER.info(
                "%s: restart adoption closed unread — nothing readable within "
                "%.0f min of registration (#914)",
                self.name, self.BOOT_ADOPTION_WINDOW_S / 60,
            )
            return False
        return True

    def record_deactivated(self) -> None:
        """Record deactivation timestamp for anti-cycling."""
        self._last_deactivated = datetime.now()
        self._sem_owned = False
        self._sem_commanded = False  # (#847)
        self._observed_off_since = None

    def mark_reconciled_off(self, cooldown_until: "Optional[datetime]" = None) -> None:
        """(arc) The reconciler observed this SEM-active load is physically OFF.

        Flip the internal belief to IDLE **without** issuing a service call (the
        load is already off), clear ownership + the drift anchor, stamp the
        anti-flicker timer, and optionally hold a re-activate cooldown so SEM
        doesn't immediately fight a user's manual off.
        """
        self._status.state = DeviceState.IDLE
        self._status.current_consumption_w = 0.0
        self._status.allocated_power_w = 0.0
        # Stamp BOTH deactivation clocks: the base one (min_on / can_deactivate)
        # and the DeviceStatus one that Switch/Climate ``activate()`` read for
        # their own min_off anti-flicker — so re-activation is gated even on a
        # path that skips can_activate().
        now = datetime.now()
        self._last_deactivated = now
        self._status.last_deactivated = now
        self._sem_owned = False
        self._observed_off_since = None
        if cooldown_until is not None:
            self._external_off_until = cooldown_until

    def observed_on(self) -> bool | None:
        """(arc) The device's observed on/off state from HA, or None when it
        can't be read (no control entity, or unavailable/unknown).

        On/off loads use the control entity's state; a ``climate`` entity is
        "on" whenever its hvac_mode is not ``off``. Returning None means "don't
        know" — the reconciler leaves the belief untouched rather than guessing.
        """
        if not self.entity_id or not self.hass:
            return None
        state = self.hass.states.get(self.entity_id)
        if not state or state.state in ("unavailable", "unknown", None):
            return None
        s = str(state.state).lower()
        if s == "off":
            return False
        if s == "on":
            return True
        # climate.* and water_heater.* report their active MODE as the state
        # string (e.g. "heat", "cool", "eco", "heat_pump") — anything but "off"
        # means running. Don't add per-domain guards here; ClimateDevice
        # overrides observed_on() where mode-matching matters.
        return True

    def get_current_consumption(self) -> float:
        """Get current power consumption in W from HA entity or estimate."""
        if self.power_entity_id:
            # #641 — unit-aware; this copy had no conversion either.
            watts = power_state_to_watts(self.hass.states.get(self.power_entity_id))
            if watts is not None:
                return watts
        return self._status.current_consumption_w

    @property
    def desired_state(self) -> str:
        """(arc Phase 3) SEM's intent for this device, as an explicit model.

        - ``off``  — SEM never drives it (control_mode = off)
        - ``on``   — SEM wants it drawing (it's active under SEM management)
        - ``idle`` — SEM is not allocating to it right now

        Formalizes the OFF / IDLE / ON trichotomy the EV reconciler uses, for
        the card and diagnostics — so "why is this load on?" is answerable.
        """
        from ..features.device_axes import device_mode_permits
        if not device_mode_permits(self):
            return "off"
        return "on" if (self.is_active and self._sem_owned) else "idle"

    def to_dict(self) -> Dict[str, Any]:
        """Serialize device info for sensors/diagnostics."""
        obs = self.observed_on()
        d: Dict[str, Any]
        d = {
            "device_id": self.device_id,
            "name": self.name,
            "type": self.device_type.value,
            "priority": self.priority,
            "min_power_threshold": self.min_power_threshold,
            "state": self._status.state.value,
            "current_consumption_w": self._status.current_consumption_w,
            "allocated_power_w": self._status.allocated_power_w,
            "enabled": self._enabled,
            "activation_count": self._status.activation_count,
            # (arc Phase 3) intent + reality + ownership, for the card and
            # field debugging: is it on because SEM wants it on, or externally?
            "desired_state": self.desired_state,
            "observed_on": obs,
            "sem_owned": self._sem_owned,
            # (#768) The day's energy, with its provenance attached. Present on
            # EVERY device, not only ones with runtime goals configured — the
            # energy balance (#767) needs the unconfigured loads most of all.
            "daily_energy_kwh": round(self._daily_energy_kwh, 3),
            "daily_energy_source": self._daily_energy_source,
            "daily_energy_measured": self.daily_energy_is_measured,
            "daily_energy_blind_s": round(self._daily_energy_blind_s, 1),
        }
        if (self.daily_min_runtime_sec > 0 or self.daily_max_runtime_sec > 0
                or self.battery_assist_enabled or self.battery_eligible_overnight):
            d.update({
                "daily_min_runtime_sec": self.daily_min_runtime_sec,
                "daily_runtime_accumulated_sec": round(self._daily_runtime_accumulated_sec, 1),
                "top_up_policy": self.top_up_policy,
                "remaining_daily_runtime_sec": round(self.remaining_daily_runtime_sec, 1),
                "offpeak_forced": self._offpeak_forced,
                # (#620) max cap + battery tiers — surfaced for the card + the
                # allocation, and PERSISTED (the max cap is restored across a
                # restart, closing the #559 HIGH-1 un-persisted-cap bug).
                "daily_max_runtime_sec": self.daily_max_runtime_sec,
                "daily_max_runtime_reached": self.daily_max_runtime_reached,
                "battery_assist_enabled": self.battery_assist_enabled,
                "battery_eligible_overnight": self.battery_eligible_overnight,
            })
        # Dependency info (#122)
        if self.depends_on:
            d["depends_on"] = self.depends_on
            d["dependency_mode"] = self.dependency_mode
            blocked = self.blocked_by_dependency
            d["blocked_by"] = blocked
        return d


if TYPE_CHECKING:   # every class that mixes it in is a ControllableDevice
    _TypedDevice = ControllableDevice
else:
    _TypedDevice = object


class ComfortBandMixin(_TypedDevice):
    """(#705) The thermal comfort band, shared by every device class that
    can hold a room at a temperature — ClimateDevice (Phase 1) and
    SwitchDevice heaters (Phase 2).

    A MIXIN rather than per-class copies on purpose: the one-mode-fixed /
    siblings-left-blind shape is this codebase's most-repeated bug class,
    and a band duplicated into SwitchDevice would drift the first time a
    fix lands in one copy.

    Subclass hooks:
    - ``_comfort_direction()`` — "cool" or "heat". Default heat (switch
      loads are heaters; a switch-driven cooler is follow-up work).
      ClimateDevice derives it from ``hvac_mode``.
    - ``_comfort_fallback_reading()`` — a thermometer of last resort when
      no ``comfort_entity`` is configured. Default None (a relay has
      nothing to fall back to); ClimateDevice reads its entity's own
      ``current_temperature``.
    """

    # (#594/#1344) The house is away. Stamped every cycle by the coordinator
    # on every device that carries the band — one place reads the switch.
    vacation: bool = False
    # A load SEM found is a heater only once its band is set up (Keep at and
    # Run now past), so away leaves it alone without one. The hot-water and heat-pump controllers
    # heat for comfort by nature: away pauses them band or not.
    away_needs_band: bool = True

    # Class-level defaults: a device that never received comfort goals
    # carries a disengaged band instead of AttributeErrors.
    comfort_entity: str = ""
    comfort_target: float = 0.0
    comfort_offset: float = 0.0
    comfort_limit: float = 0.0
    # (#1081) "Also in the cheapest-heat hours": a planned cheap block heats on
    # to the top (Keep at + Extra) instead of stopping at Keep at. Off unless
    # the user ticks it; it only counts where ``comfort_preheat_on`` says so.
    preheat: bool = False
    # (#688) extra watts a fresh START needs on top of the threshold.
    start_reserve_w: float = 0.0

    def _comfort_direction(self) -> str:
        return "heat"

    def _comfort_fallback_reading(self) -> Optional[float]:
        return None

    def _comfort_anchor_c(self) -> float | None:
        """The LIVE anchor the band rides, in °C — or None.

        (#705, Azlinon's review) A thermostat has its own schedule:
        night setback, presence logic, Ecobee/Nest native pre-cool. An
        absolute typed into SEM silently fights it the first time the
        setpoint moves, so where a live setpoint exists it IS the
        target, and the typed values only contribute their deltas.
        Default None: a relay heater has no setpoint to ride, and the
        typed absolutes stay authoritative (ClimateDevice overrides).
        """
        return None

    def _install_unit_is_f(self) -> bool:
        """True when the install's display unit is Fahrenheit.

        Exact °F spellings only — anything unrecognised is assumed °C,
        the same contract as temperature_state_to_celsius. A substring
        test here once classified a mock repr as Fahrenheit.
        """
        try:
            unit = str(getattr(getattr(self.hass.config, "units", None),
                               "temperature_unit", "") or "").strip()
        except Exception:  # noqa: BLE001 — unit lookup must never kill the band
            unit = ""
        return unit in ("°F", "F", "fahrenheit", "Fahrenheit")

    def _attribute_temp_c(self, raw: Any) -> float | None:
        """An entity ATTRIBUTE temperature (``current_temperature``,
        ``temperature``) in °C, or None. Attributes carry no unit — they are
        in the install's display unit. (#1062) One copy for every device
        that reads one; the climate unit and the hot water tank both do."""
        try:
            value = float(raw)
        except (TypeError, ValueError):
            return None
        if self._install_unit_is_f():
            return (value - 32.0) * 5.0 / 9.0
        return value

    def _comfort_thresholds_c(self) -> tuple[float, float, float]:
        """(target, offset, limit) in °C.

        The user TYPES the thresholds in the install's display unit —
        HA's own convention for every temperature input; a °F user must
        never be asked to think in °C. Comparison happens in °C because
        the readings are normalised there. The offset is a temperature
        DIFFERENCE and converts linearly (Δ°F × 5/9); converting it
        affinely like the absolute temperatures would shift the banked
        bound by −17.8 °C.
        """
        t, o, l = self.comfort_target, self.comfort_offset, self.comfort_limit
        if self._install_unit_is_f():
            t, o, l = ((t - 32.0) * 5.0 / 9.0,
                       o * 5.0 / 9.0,
                       (l - 32.0) * 5.0 / 9.0)
        # (#705, Azlinon) Ride the live setpoint where one exists: the
        # typed target/limit contribute only their DELTA, so a schedule
        # or presence change on the thermostat moves the whole band
        # without touching SEM config. The delta is computed AFTER unit
        # conversion — differences convert linearly, absolutes affinely.
        try:
            anchor = self._comfort_anchor_c()
        except Exception:  # noqa: BLE001 — a broken anchor is no anchor
            anchor = None
        if anchor is not None:
            l = anchor + (l - t)
            t = anchor
        return (t, o, l)

    def _comfort_reading(self) -> float | None:
        """The room temperature in °C, or None.

        An explicit ``comfort_entity`` reads that sensor's state (its own
        unit_of_measurement decides the conversion — the #727 contract);
        without one the subclass fallback answers, if it has one.
        """
        if not self.hass:
            return None
        if self.comfort_entity:
            state = self.hass.states.get(self.comfort_entity)
            if state is None:
                return None
            from ..coordinator.units import temperature_state_to_celsius
            return temperature_state_to_celsius(state, None)
        return self._comfort_fallback_reading()

    @property
    def comfort_state(self) -> str:
        """forced / willing / banked / disengaged — and disengaged while the
        house is away (#594/#1344): no planned run, no banking, no banked
        stop. The too-cold limit is asked through ``comfort_away_heats``."""
        if getattr(self, "vacation", False) is True:
            return "disengaged"
        return self._comfort_band_state()

    def away_pauses(self) -> bool:
        """(#1344) Is this device paused because the house is away? A heater
        with its band set up, and a controller that only heats for comfort."""
        if getattr(self, "vacation", False) is not True:
            return False
        # set up, not "reading right now": a heater whose thermometer went
        # silent on holiday stays paused, it does not ride the sun blind
        return (self.away_needs_band is not True
                or bool(self.comfort_target and self.comfort_limit))

    def comfort_away_floor_open(self) -> bool:
        """(#1344) While away a too-cold run heats only back above the limit
        (limit + the start gap), not on to Keep at."""
        temp = self._comfort_reading()
        if temp is None:
            return False
        try:
            limit_c = float(self._comfort_thresholds_c()[2])
        except Exception:  # noqa: BLE001 — an unreadable band heats nothing
            return False
        gap = self.comfort_goal_start_gap_c()
        if self._comfort_direction() == "cool":
            return float(temp) > limit_c - gap
        return float(temp) < limit_c + gap

    def comfort_away_heats(self, running: bool = False, *, peek: bool = False) -> bool:
        """(#1344) While away: does the too-cold limit heat now? At or past
        the limit it starts; a run it started goes on until the reading is
        back above the limit by the start gap. (#1369) ``peek``: no write."""
        state = self._comfort_band_peek()[0] if peek else self._comfort_band_state()
        if state == "forced":
            return True
        return bool(running and state == "willing"
                    and getattr(self, "_comfort_floor_run", False) is True
                    and self.comfort_away_floor_open())

    def _comfort_band_state(self) -> str:
        """forced / willing / banked / disengaged, whatever away says.

        Direction from ``_comfort_direction()``: cool forces ABOVE the
        limit and banks down to target − offset; heat is the mirror.
        Boundary readings count as crossed. DISENGAGED — fields unset,
        thermometer silent, or a band on the wrong side of its target —
        behaves byte-for-byte like a device without a band: a dead
        sensor never forces a run and never parks the device.
        """
        state, misconfigured = self._comfort_band_peek()
        if misconfigured and not getattr(self, "_comfort_misconfig_warned", False):
            self._comfort_misconfig_warned = True
            _LOGGER.warning(
                "%s: comfort band misconfigured (direction=%s target=%.1f "
                "limit=%.1f) — cool needs limit > target, heat needs "
                "limit < target; band disengaged",
                self.name,
                "cool" if self._comfort_direction() == "cool" else "heat",
                self.comfort_target, self.comfort_limit,
            )
        return state

    def _comfort_band_peek(self) -> tuple[str, bool]:
        """(#1369) ``(state, misconfigured)`` — the band state with NO write
        and no log: the shadow goal comparison reads it, the one-time warning
        stays in ``_comfort_band_state``."""
        if not (self.comfort_target and self.comfort_limit):
            return "disengaged", False
        cooling = self._comfort_direction() == "cool"
        if ((cooling and self.comfort_limit <= self.comfort_target)
                or (not cooling and self.comfort_limit >= self.comfort_target)):
            return "disengaged", True
        temp = self._comfort_reading()
        if temp is None:
            return "disengaged", False
        target_c, offset_c, limit_c = self._comfort_thresholds_c()
        if cooling:
            if temp >= limit_c:
                return "forced", False
            if temp <= target_c - offset_c:
                return "banked", False
        else:
            if temp <= limit_c:
                return "forced", False
            if temp >= target_c + offset_c:
                return "banked", False
        return "willing", False

    def _peek_comfort_state(self) -> str:
        """(#1369) ``comfort_state`` without the warning flag's write."""
        if getattr(self, "vacation", False) is True:
            return "disengaged"
        return self._comfort_band_peek()[0]

    # ── (#638 Phase 3) the band becomes PLANNABLE ──────────────────────
    # The drift learners eat one reading per cycle, split by whether the
    # device was running. Buffers are created per INSTANCE on first use —
    # a class-level deque would share one room's history across every
    # room (the mutable-default trap).

    _COMFORT_SAMPLE_WINDOW_H = 4.0

    def _ensure_comfort_buffers(self) -> None:
        if getattr(self, "_comfort_on_samples", None) is None:
            from collections import deque
            self._comfort_on_samples: deque[Any]
            self._comfort_on_samples = deque(maxlen=720)
            self._comfort_off_samples: deque[Any]
            self._comfort_off_samples = deque(maxlen=720)

    def record_comfort_sample(self, now: datetime) -> None:
        """Feed the drift learners from the reading SEM already takes.

        No engaged band or no reading → no sample: an unavailable
        thermometer must not teach the model a flat line.
        """
        if not (self.comfort_target and self.comfort_limit):
            return
        temp = self._comfort_reading()
        if temp is None:
            return
        self._ensure_comfort_buffers()
        buf = (self._comfort_on_samples if self.is_active
               else self._comfort_off_samples)
        buf.append((now, temp))
        cutoff = now - timedelta(hours=self._COMFORT_SAMPLE_WINDOW_H)
        for b in (self._comfort_on_samples, self._comfort_off_samples):
            while b and b[0][0] < cutoff:
                b.popleft()

    def drift_fold(self, now: datetime, outdoor_fn: Callable[..., Any] | None = None) -> None:
        """(#1081) Once per clock hour: every finished hour in which this
        device never ran becomes one stored row (slope, mean, outdoor). RECORD
        ONLY: nothing in the plan reads these rows (see ``drift_store``)."""
        from ..coordinator import drift_store as ds
        from ..coordinator.comfort_drift import learn_drift
        hour = int(now.timestamp() // 3600)
        if getattr(self, "_drift_seen_hour", None) == hour:
            return
        self._drift_seen_hour = hour
        rows = list(getattr(self, "_drift_rows", None) or [])
        last = rows[-1][0] if rows else hour - ds.KEEP_HOURS
        by_hour: dict[int, Any]
        by_hour = {}
        for key, buf in (("on", getattr(self, "_comfort_on_samples", None)),
                         ("off", getattr(self, "_comfort_off_samples", None))):
            for ts, temp in (buf or ()):
                h = int(ts.timestamp() // 3600)
                if last < h < hour:
                    by_hour.setdefault(h, {"on": [], "off": []})[key].append(
                        (ts, temp))
        outdoor = None
        for h in sorted(by_hour):
            off = by_hour[h]["off"]
            est = None if by_hour[h]["on"] else learn_drift(off)
            if est is None:
                continue
            if outdoor is None and callable(outdoor_fn):
                outdoor = outdoor_fn()
            rows.append(ds.make_row(
                h, est.rate_c_per_h, sum(v for _, v in off) / len(off),
                outdoor, len(off)))
        self._drift_rows = ds.prune(rows, hour)

    def drift_restore(self, stored: Any, now: datetime) -> None:
        """(#1081) Load the stored rows once per device; a damaged store is
        a fresh start."""
        from ..coordinator import drift_store as ds
        self._drift_restored = True
        hour = int(now.timestamp() // 3600)
        mine = list(getattr(self, "_drift_rows", None) or [])
        merged = {r[0]: r for r in ds.sanitize(stored, hour)}
        merged.update({r[0]: r for r in mine})
        self._drift_rows = [merged[h] for h in sorted(merged)]

    def drift_memo(self) -> dict[str, list[list[Any]]] | None:
        """(#1081) The rows for the store; None when there are none."""
        rows = getattr(self, "_drift_rows", None)
        return {"hours": [list(r) for r in rows]} if rows else None

    def drift_summary(self) -> dict[str, Any] | None:
        """(#1081) The Diagnose summary of the stored rows, or None."""
        from ..coordinator import drift_store as ds
        return ds.summarize(getattr(self, "_drift_rows", None) or [])

    #: (#1102) One hour at the rating when no heating rate is learned yet —
    #: the run stops at Keep at by itself, so too much is never bought.
    COMFORT_GOAL_FALLBACK_H = 1.0

    #: (#1102) How far below Keep at a planned run STARTS. A run already
    #: going heats on to Keep at. Without the gap a tank 0.1 °C under Keep
    #: at was started in its block, reached Keep at a minute later and then
    #: ran its minimum time on bought power (.175, 11.11: 49.86 °C, 0.5 kWh).
    COMFORT_GOAL_START_GAP_C = 1.0

    def comfort_goal_start_gap_c(self) -> float:
        """(#1102) The start gap in °C: 1 °C, or half the band between Keep
        at and the too-cold limit when the band is narrower than 2 °C."""
        try:
            target_c, _offset_c, limit_c = self._comfort_thresholds_c()
            band = abs(float(target_c) - float(limit_c))
        except Exception:  # noqa: BLE001 — an unreadable band has no gap
            return 0.0
        return min(self.COMFORT_GOAL_START_GAP_C, band / 2.0)

    def comfort_run_power_w(self) -> float:
        """(#1344) What a Keep at run draws, for the plan: a load driven by
        amperes names its full power (it has no rating of its own), every
        other load its rating. Without this an ampere heater asked the plan
        for nothing, so its Keep at hour was never planned."""
        full = getattr(self, "heater_full_w", None)
        if callable(full):
            try:
                value = float(full())
            except Exception:  # noqa: BLE001 — fall back to the rating
                value = 0.0
            if value > 0:
                return value
        return float(getattr(self, "rated_power", 0.0) or 0.0)

    def comfort_goal_may_buy(self) -> bool:
        """(#1102) May Keep at be reached with BOUGHT power? Only when the
        user allows the grid for this load ("Finish overnight via: Grid").
        Solar only is solar only, as for a car: the sun keeps the tank, a
        planned cheap hour is not bought. The too-cold limit is the user's
        own emergency line and is not asked here."""
        return getattr(self, "top_up_policy", "solar_only") == "cheap_hours"

    def comfort_goal_may_use_battery(self) -> bool:
        """(#1349) May Keep at be reached at night from the house battery?
        Only with "Finish overnight from: Battery". That is not buying: the
        grid rule (``comfort_goal_may_buy``) stays its own question."""
        return getattr(self, "battery_eligible_overnight", False) is True

    def comfort_preheat_supported(self) -> bool:
        """(#1081) Can this load pre-heat? A heating band on a load switched by
        a contact, a switch or a boost, or a heat pump whose boost raises its
        setpoint (the setpoint the unit had is put back at the end of a run).
        A band that rides the unit's own live setpoint is out."""
        try:
            return (self._comfort_direction() == "heat"
                    and self._comfort_anchor_c() is None)
        except Exception:  # noqa: BLE001 — an unreadable band offers nothing
            return False

    def comfort_preheat_on(self) -> bool:
        """(#1081) Does the tick count? Ticked, supported, and the load may
        buy from the grid: the pre-heat hours are bought hours."""
        return (self.preheat is True and self.comfort_preheat_supported()
                and self.comfort_goal_may_buy())

    def comfort_preheat_top_c(self) -> Any:
        """(#1081) The top a pre-heat run heats to, in °C: Keep at + Extra, or
        the device's own top (a tank's, capped at its Legionella target)."""
        own = getattr(self, "band_top_c", None)
        if callable(own):
            return own()
        target_c, offset_c, _limit_c = self._comfort_thresholds_c()
        return float(target_c) + max(0.0, float(offset_c or 0.0))

    def comfort_preheat_open(self) -> bool:
        """(#1081) Is a pre-heat run still short of its top? The one question
        layer 1 asks to run on past Keep at."""
        if not self.comfort_preheat_on():
            return False
        temp = self._comfort_reading()
        top = self.comfort_preheat_top_c()
        return temp is not None and top is not None and float(temp) < float(top)

    def comfort_goal_wants_start(self) -> bool:
        """(#1102) Is the reading far enough from Keep at to START a planned
        run? The one rule for the plan's ask and for layer 1's start."""
        temp = self._comfort_reading()
        if temp is None:
            return False
        target_c = float(self._comfort_thresholds_c()[0])
        gap = self.comfort_goal_start_gap_c()
        if self._comfort_direction() == "cool":
            return float(temp) >= target_c + gap
        return float(temp) <= target_c - gap

    def comfort_plan_demand(self, now: datetime, goal: bool = False) -> dict[str, Any] | None:
        """The band's plannable ask: ``{"energy_kwh", "deadline"}`` or None.

        (#1102) ``goal=True`` (the heater ladder leads): Keep at is a goal.
        Below it the band asks for the energy to reach it — by the plan's
        own deadline (the night's end) — whatever the drift model says;
        the run stops at Keep at, so Extra stays for the sun.

        'The room hits the limit at T (free-running drift), banking back
        to target costs E kWh (learned active rate)' — the deadline-shaped
        demand the day planner packs into surplus/cheap windows. None on
        every doubt: forced rooms belong to the reactive layer, banked
        rooms have nothing to bank, a missing model must never invent a
        demand.
        """
        # (#1344) away: the plan is asked nothing — comfort_state is
        # disengaged then, so this also returns None
        if self.comfort_state != "willing":
            return None
        from ..coordinator.comfort_drift import (
            banking_energy_kwh, learn_drift, time_to_limit,
        )
        if goal:
            return self._comfort_goal_demand(banking_energy_kwh, learn_drift,
                                             now=now, time_to_limit=time_to_limit)
        off = learn_drift(list(getattr(self, "_comfort_off_samples", None)
                               or ()))
        if off is None:
            return None
        temp = self._comfort_reading()
        if temp is None:
            return None
        direction = self._comfort_direction()
        target_c, _offset_c, limit_c = self._comfort_thresholds_c()
        deadline = time_to_limit(off, current_c=temp, limit_c=limit_c,
                                 direction=direction, now=now)
        if deadline is None:
            return None
        on = learn_drift(list(getattr(self, "_comfort_on_samples", None)
                              or ()))
        if on is None:
            return None
        kwh = banking_energy_kwh(
            current_c=temp, target_c=target_c, direction=direction,
            # (#705 Ph3) bank the FULL band — the edge is where the run
            # naturally stops (the state flips to banked there).
            offset_c=_offset_c,
            active_rate_c_per_h=on.rate_c_per_h,
            rated_power_w=float(getattr(self, "rated_power", 0.0) or 0.0))
        if not kwh:
            return None
        return {"energy_kwh": kwh, "deadline": deadline}


    def _comfort_goal_demand(self, banking_energy_kwh: Callable[..., Any], learn_drift: Callable[[list[tuple[datetime, float]]], DriftEstimate | None], now: datetime | None = None,
                             time_to_limit: Callable[..., Any] | None = None) -> dict[str, float | Any | None] | None:
        """(#1102) Energy to reach Keep at, or None when already there.
        (#1081) With the pre-heat tick in effect and a learned heating rate,
        the ask reaches the top (Keep at + Extra) instead."""
        temp = self._comfort_reading()
        if temp is None:
            return None
        direction = self._comfort_direction()
        target_c, _offset_c, limit_c = self._comfort_thresholds_c()
        on = learn_drift(list(getattr(self, "_comfort_on_samples", None) or ()))
        keep_c = target_c
        if on is not None and self.comfort_preheat_on():
            # without a rate the ask stays as it is: one hour to Keep at
            # never below Keep at: a cap under it must not shrink the ask
            target_c = max(target_c, self.comfort_preheat_top_c() or target_c)
        below = temp > target_c if direction == "cool" else temp < target_c
        if not below:
            return None
        # Without the grid allowed there is nothing to plan: the sun keeps it.
        if not self.comfort_goal_may_buy():
            return None
        # A tank inside the start gap asks for nothing — unless it is
        # already heating: that run goes on to Keep at, so its block stays.
        if not self.is_active and not self.comfort_goal_wants_start():
            return None
        rated = self.comfort_run_power_w()
        if rated <= 0:
            return None
        kwh = None
        if on is not None:
            kwh = banking_energy_kwh(
                current_c=temp, target_c=target_c, direction=direction,
                offset_c=0.0, active_rate_c_per_h=on.rate_c_per_h,
                rated_power_w=rated)
        if kwh is None:
            kwh = rated / 1000.0 * self.COMFORT_GOAL_FALLBACK_H
        if not kwh:
            return None
        ask = {"energy_kwh": kwh, "deadline": None}
        # (#1395) When the room will reach its too-cold limit, from the learned
        # cooling rate: the plan must place the run before that, not in the
        # night's cheapest hours. Past the limit SEM heats at any price — the
        # very cost the cheap hours were meant to avoid. No learned rate, no
        # time: the plan keeps the night's end, as before.
        if now is not None and callable(time_to_limit):
            off = learn_drift(list(getattr(self, "_comfort_off_samples", None)
                                   or ()))
            if off is not None:
                limit_at = time_to_limit(off, current_c=temp, limit_c=limit_c,
                                         direction=direction, now=now)
                if limit_at is not None:
                    ask["limit_at"] = limit_at
        if target_c != keep_c:
            # (#1081) the part above Keep at is bought in cheap hours only
            ask["cheap_only_kwh"] = self._preheat_extra_kwh(
                banking_energy_kwh, cast(Any, on), temp, keep_c, direction, rated, kwh)
        return ask

    def _preheat_extra_kwh(self, banking_energy_kwh: Callable[..., Any], on: DriftEstimate, temp: float, keep_c: float,
                           direction: str, rated: float, total_kwh: float) -> float:
        """(#1081) The kWh of a pre-heat ask above Keep at: the whole ask less
        what Keep at alone would take (nothing, once at or past Keep at)."""
        below = temp > keep_c if direction == "cool" else temp < keep_c
        base = (banking_energy_kwh(
            current_c=temp, target_c=keep_c, direction=direction,
            offset_c=0.0, active_rate_c_per_h=on.rate_c_per_h,
            rated_power_w=rated) or 0.0) if below else 0.0
        return max(0.0, float(total_kwh) - float(base))
    def comfort_plan_blocker(self) -> Optional[str]:
        """(#1081) Why the plan got NO comfort ask from this device, as a
        reason code (``reason_codes.LOAD_NOASK_*``), or None when it asks.
        Same order as ``_comfort_goal_demand``; read-only."""
        from ..coordinator import reason_codes as RC
        # the plan builder looks at the mode first
        if getattr(self, "control_mode",
                   DeviceControlMode.SURPLUS) != DeviceControlMode.SURPLUS:
            return RC.LOAD_NOASK_MODE
        if getattr(self, "vacation", False) is True:
            return RC.LOAD_NOASK_AWAY
        if not (self.comfort_target and self.comfort_limit):
            return RC.LOAD_NOASK_NO_BAND
        state, bad = self._comfort_band_peek()
        if bad:
            return RC.LOAD_NOASK_BAND_WRONG
        if self._comfort_reading() is None:
            return RC.LOAD_NOASK_NO_READING
        if state == "forced":
            return RC.LOAD_NOASK_TOO_COLD
        if state != "willing":
            return RC.LOAD_NOASK_WARM
        if not self.comfort_goal_may_buy():
            return RC.LOAD_NOASK_SOLAR_ONLY
        if not self.is_active and not self.comfort_goal_wants_start():
            return RC.LOAD_NOASK_NOT_FAR
        return None

    # The band speaks through the three generic properties every surplus
    # pass already reads — no new controller clauses; peak shed,
    # anti-cycling, priority and LIFO apply to comfort runs unchanged.

    @property
    def has_runtime_deficit(self) -> bool:
        """FORCED reads as a deficit ⇒ the deficit-driven paid passes
        engage exactly per the user's #620 source-axis opt-ins. The daily
        max cap outranks the force: a unit that has run its configured
        maximum is done, breach or no breach."""
        if super().has_runtime_deficit:
            return True
        if self.daily_max_runtime_reached:
            return False
        return self._enabled and self.comfort_state == "forced"

    @property
    def stop_condition_met(self) -> bool:
        """BANKED reads as the stop condition ⇒ surplus stops feeding a
        room already conditioned past target ∓ offset. ORs with the
        existing ``stop_entity`` override — they compose."""
        if super().stop_condition_met:
            return True
        return self.comfort_state == "banked"

    @property
    def daily_targets_met(self) -> bool:
        """A met runtime floor must NOT stand the paid sources down while
        comfort is breached — the floor is about runtime, the breach is
        about now."""
        if self.comfort_state == "forced":
            return False
        return super().daily_targets_met


class SwitchDevice(ComfortBandMixin, ControllableDevice):
    """On/off device (hot water relay, smart plugs, etc.).

    When surplus >= min_power_threshold, the switch is turned on.
    When surplus drops, the switch is turned off.
    """

    def __init__(
        self,
        hass: HomeAssistant,
        device_id: str,
        name: str,
        rated_power: float,
        priority: int = 5,
        min_power_threshold: float = 0.0,
        entity_id: Optional[str] = None,
        power_entity_id: Optional[str] = None,
        min_on_time: int = 300,
        # (#688) 300 s (was 60): a deferrable load like a pool pump should not be
        # re-startable a minute after it stopped. With min_on also 300 s this caps
        # cycling at a ~10-min period and lets min_on hold the load through a
        # passing cloud instead of stopping. Overridden per-load via the
        # min_off_time_min goal; subclasses (hot water) pass their own.
        min_off_time: int = 300,
        daily_min_runtime_sec: int = 0,
        daily_max_runtime_sec: int = 0,        # (#620) 0 = uncapped
        battery_assist_enabled: bool = False,  # (#620) Tier 1 — Solar + battery
        battery_eligible_overnight: bool = False,  # (#620) Tier 2 — overnight
        energy_entity_id: Optional[str] = None,
    ) -> None:
        # (#576) 1 kW default for a sensor-less / discovery-zero switch: a saner
        # floor than 0 W (which left the activation threshold tiny, so the
        # switch turned on at any surplus and imported the rest from grid).
        # When a power sensor IS present, calibrate_rated_power() learns the
        # real draw and snaps up from here.
        rp = rated_power if (rated_power and rated_power > 0) else DEFAULT_DEVICE_RATED_POWER
        super().__init__(
            hass, device_id, name, priority,
            min_power_threshold or rp,
            entity_id, power_entity_id,
            energy_entity_id=energy_entity_id,
        )
        self.rated_power = rp
        # (#744) Label the invention. A discovered load is built from its live
        # power sensor, which reads 0 W for as long as the load is off — so
        # "0" here means "not measured yet", never "draws nothing", and the
        # 1 kW above is a placeholder that calibrate_rated_power may replace
        # in either direction.
        self.rated_power_measured = bool(rated_power and rated_power > 0)
        # (#644) ONE anti-cycle mechanism: the legacy min_on_time/min_off_time
        # knobs map onto the base-layer min_on_seconds/min_off_seconds, whose
        # epochs (_last_activated/_last_deactivated) are rebuild-transplanted
        # (#620 _VOLATILE_CONTROL_FIELDS). Pre-#644 the subclasses kept a
        # SECOND clock on _status.last_* — wiped on every rediscovery rebuild,
        # so a compressor could short-cycle 20 s after stopping.
        self.min_on_seconds = int(min_on_time)
        self.min_off_seconds = int(min_off_time)
        self.daily_min_runtime_sec = daily_min_runtime_sec
        self.daily_max_runtime_sec = daily_max_runtime_sec
        self.battery_assist_enabled = battery_assist_enabled
        self.battery_eligible_overnight = battery_eligible_overnight

    @property
    def min_on_time(self) -> int:
        """(#644) alias of the unified anti-cycle knob."""
        return self.min_on_seconds

    @min_on_time.setter
    def min_on_time(self, v: int) -> None:
        self.min_on_seconds = int(v)

    @property
    def min_off_time(self) -> int:
        """(#644) alias of the unified anti-cycle knob."""
        return self.min_off_seconds

    @min_off_time.setter
    def min_off_time(self, v: int) -> None:
        self.min_off_seconds = int(v)

    @property
    def device_type(self) -> DeviceType:
        return DeviceType.SWITCH

    # (#766) Domains whose entity state IS an on/off truth. observed_on()'s
    # climate fallthrough deliberately reads any mode-string as "on", so the
    # per-cycle belief sync must be stricter: a charger's current-control
    # number reporting "6.0" is not a running load.
    _BELIEF_SYNC_DOMAINS = ("switch", "input_boolean", "light", "fan")

    def sync_belief_to_observation(self) -> bool:
        """(#766) Per-cycle twin of ``adopt_if_running``: belief follows
        the switch.

        ``is_active`` is SEM's belief, updated only by its own
        activate()/deactivate() and the one-shot adoption at registration
        — so a switch turning ON later (an external actuator, a user's
        hand, a box self-start) was invisible: never seen active, never
        deactivated, runtime never accrued (the N2 pool ran 00:00→07:50
        against an idle belief). Called for every load at the top of the
        surplus walk. Returns True when the belief moved.

        An external ON adopts with ``_sem_owned = True`` — the same
        semantics ``adopt_if_running`` established for the restart case:
        the device comes under normal control, so goal gates and force
        expiry can stop it. An external OFF releases the belief without
        commanding anything: the user already acted; SEM's books follow.

        (#779) That ownership claim is gated on SURPLUS, exactly as
        ``adopt_if_running`` is at both its call sites — the one-shot's gate
        that this per-cycle twin inherited the body of but not the gate.
        ``_sem_owned`` answers "did SEM start this load?", and observing a
        switch that is on cannot answer it. Under Mode = Off the claim was a
        fabrication, and ``compute_load_intent``'s class-17 release — built
        to let go of a load SEM really *was* driving — read it and switched
        the user's dishwasher off, every cycle it turned it back on.
        The BELIEF still follows the switch at every mode: Off is
        monitoring, and monitoring means the books stay honest.
        """
        if not self.entity_id or not self.hass:
            return False
        if self.entity_id.split(".", 1)[0] not in self._BELIEF_SYNC_DOMAINS:
            return False
        state = self.hass.states.get(self.entity_id)
        if not state or state.state in ("unavailable", "unknown", None):
            return False
        observed = str(state.state).lower()
        if observed == "on" and not self.is_active:
            self._status.state = DeviceState.ACTIVE
            self._status.current_consumption_w = self.rated_power
            self._status.allocated_power_w = self.rated_power
            self._status.last_activated = datetime.now()
            self._last_activated = self._status.last_activated
            owned = self._adopt_ownership()  # (#779) gated, in one place
            _LOGGER.info(
                "%s: switch %s turned ON outside SEM — belief adopted, %s (#766)",
                self.name, self.entity_id,
                "under normal control" if owned
                else f"left to the user (mode {self.control_mode.value})",
            )
            return True
        if observed == "off" and self.is_active:
            self._status.state = DeviceState.IDLE
            self._status.current_consumption_w = 0.0
            self._status.allocated_power_w = 0.0
            self._last_deactivated = datetime.now()
            _LOGGER.info(
                "%s: switch %s turned OFF outside SEM — belief released "
                "(#766)", self.name, self.entity_id,
            )
            return True
        return False

    def _adoptable_now(self) -> Optional[bool]:
        """(#914) Is the load running on the axis SEM commands it on?
        ``None`` = the entity cannot be read yet.

        A switch's command IS its on/off state, so ``"on"`` is the whole
        answer here. A subclass that commands something else — a hot-water
        tank's SETPOINT — overrides this predicate, never the adoption
        below: the belief, the clocks and the gated claim stay in one body.
        """
        state = self.hass.states.get(cast(str, self.entity_id))
        if not state or state.state in ("unavailable", "unknown", None):
            return None
        return state.state == "on"

    def adopt_if_running(self) -> bool:
        """(#559) Re-own a switch that is physically ON at (re-)registration.

        After an HA restart SEM's internal state is IDLE while the switch
        it turned on is still ON — orphaned: no goal gate, force expiry or
        surplus logic would ever stop it. Adopting it as ACTIVE puts it
        back under normal control (and its runtime counts again).
        """
        if not self.entity_id or not self.hass or self.is_active:
            return False
        if not self._adoptable_now():
            return False
        self._status.state = DeviceState.ACTIVE
        self._status.current_consumption_w = self.rated_power
        self._status.allocated_power_w = self.rated_power
        self._status.last_activated = datetime.now()
        self._last_activated = self._status.last_activated  # (#644) unified clock
        owned = self._adopt_ownership()  # (#779) gated, in one place
        _LOGGER.info(
            "%s: %s was running at registration — belief adopted, %s",
            self.name, self.entity_id,
            "re-owned as active" if owned
            else f"left to the user (mode {self.control_mode.value})",
        )
        return True

    async def activate(self, available_watts: float) -> float:
        if not self.entity_id:
            return 0.0

        # Anti-flicker: minimum off time — the UNIFIED clock (#644): the
        # base-layer epoch survives rediscovery rebuilds via the transplant.
        if self._last_deactivated:
            elapsed = (datetime.now() - self._last_deactivated).total_seconds()
            if elapsed < self.min_off_seconds:
                return 0.0

        try:
            if not await self.send("homeassistant", "turn_on",
                                   {"entity_id": self.entity_id}):
                return 0.0   # (#1409) withheld: nothing moved, nothing claimed
            self._status.state = DeviceState.ACTIVE
            self._status.current_consumption_w = self.rated_power
            self._status.allocated_power_w = self.rated_power
            self._status.last_activated = datetime.now()
            self._last_activated = self._status.last_activated  # (#644) unified clock
            self._status.activation_count += 1
            _LOGGER.info("Activated switch device %s (%dW)", self.name, self.rated_power)
            return self.rated_power
        except Exception as e:
            _LOGGER.error("Failed to activate %s: %s", self.name, e)
            self._status.state = DeviceState.ERROR
            self._status.error_message = str(e)
            return 0.0

    async def deactivate(self) -> None:
        if not self.entity_id:
            return

        # Anti-flicker: minimum on time — the UNIFIED clock (#644).
        if self._last_activated:
            elapsed = (datetime.now() - self._last_activated).total_seconds()
            if elapsed < self.min_on_seconds:
                return

        try:
            if not await self.send("homeassistant", "turn_off",
                                   {"entity_id": self.entity_id}):
                return   # (#1409) withheld: still on, so still believed on
            self._status.state = DeviceState.IDLE
            self._status.current_consumption_w = 0.0
            self._status.allocated_power_w = 0.0
            self._status.last_deactivated = datetime.now()
            self._last_deactivated = self._status.last_deactivated  # (#644) unified clock
            _LOGGER.info("Deactivated switch device %s", self.name)
        except Exception as e:
            _LOGGER.error("Failed to deactivate %s: %s", self.name, e)
            self._status.state = DeviceState.ERROR
            self._status.error_message = str(e)

    async def adjust_power(self, available_watts: float) -> float:
        # Switch devices are on/off only - no adjustment possible
        if self.is_active:
            return self.get_current_consumption()
        return 0.0


#: (#1323) ``hvac_mode`` value: SEM picks heat or cool from the outdoor
#: outlook. Not an HA climate mode — HA's own ``auto`` stays the unit's.
HVAC_BY_FORECAST = "by_forecast"
#: Every mode a climate unit may be given (the service's list, in one place).
CLIMATE_HVAC_MODES = ("cool", "heat", "heat_cool", "dry", "fan_only", "auto",
                      HVAC_BY_FORECAST)


class ClimateDevice(ComfortBandMixin, ControllableDevice):
    """On/off surplus control for a ``climate.*`` entity (#569).

    An air-conditioner / heat pump exposed only as a ``climate.*`` entity has
    no switch to flip and no ``number`` to write — you drive it with
    ``climate.set_hvac_mode`` and ``climate.set_temperature``. This is the
    on/off analog of :class:`SwitchDevice` for such units:

    - surplus available → set the configured ``hvac_mode`` (e.g. ``cool``) and,
      if given, a comfort ``target_temperature`` — i.e. turn the unit ON;
    - surplus drops → ``hvac_mode: off`` — turn the unit OFF.

    The active ``hvac_mode`` is configurable, so one type covers AC-cooling
    (``cool``) and heating (``heat`` / ``heat_cool``). Unlike
    :class:`SetpointDevice` (which only nudges a heat-pump setpoint and never
    turns the unit off), this drives real on/off load shifting and so slots
    into the priority / peak-shed / daily-goal machinery like a switch.
    """

    def __init__(
        self,
        hass: HomeAssistant,
        device_id: str,
        name: str,
        rated_power: float,
        priority: int = 5,
        min_power_threshold: float = 0.0,
        entity_id: Optional[str] = None,
        power_entity_id: Optional[str] = None,
        hvac_mode: str = "cool",
        target_temperature: Optional[float] = None,
        min_on_time: int = 300,
        min_off_time: int = 60,
        daily_min_runtime_sec: int = 0,
        daily_max_runtime_sec: int = 0,        # (#620) 0 = uncapped
        battery_assist_enabled: bool = False,  # (#620) Tier 1 — Solar + battery
        battery_eligible_overnight: bool = False,  # (#620) Tier 2 — overnight
        energy_entity_id: Optional[str] = None,
        comfort_entity: str = "",          # (#705) temp sensor; "" = the
        comfort_target: float = 0.0,       # climate entity's own thermometer
        comfort_offset: float = 0.0,
        comfort_limit: float = 0.0,        # 0.0 = band disabled — a true 0 °C
                                           # threshold needs 0.1 (sentinel)
    ) -> None:
        super().__init__(
            hass, device_id, name, priority,
            min_power_threshold or rated_power,
            entity_id, power_entity_id,
            energy_entity_id=energy_entity_id,
        )
        self.rated_power = rated_power
        # (#1323) ``by_forecast``: SEM picks heat or cool itself, from the
        # outdoor outlook the coordinator stamps each cycle. ``hvac_mode``
        # (the property below) is then the mode in force; every other
        # value is the user's fixed mode, exactly as before.
        self._season_mode: Optional[str] = None
        self._season_since: Optional[datetime] = None
        self.outdoor_outlook_c: Optional[float] = None
        self.hvac_mode = hvac_mode or "cool"
        self.target_temperature = target_temperature
        # (#644) unified anti-cycle knobs (see SwitchDevice)
        self.min_on_seconds = int(min_on_time)
        self.min_off_seconds = int(min_off_time)  # routes via the property below
        self.daily_min_runtime_sec = daily_min_runtime_sec
        self.daily_max_runtime_sec = daily_max_runtime_sec
        self.battery_assist_enabled = battery_assist_enabled
        self.battery_eligible_overnight = battery_eligible_overnight
        # (#705) thermal comfort band — the HotWaterController three-
        # temperature pattern (min/solar-target/max), generalized and
        # mirrored for cooling. target+limit both set AND a live reading
        # = engaged; anything less = disengaged = pre-#705 behaviour.
        self.comfort_entity = comfort_entity or ""
        self.comfort_target = float(comfort_target or 0.0)
        self.comfort_offset = float(comfort_offset or 0.0)
        self.comfort_limit = float(comfort_limit or 0.0)

    @property
    def device_type(self) -> DeviceType:
        return DeviceType.CLIMATE

    # (#705) Compressor guard: while the comfort band is engaged, the
    # off→on gap is floored at 180 s regardless of the configured window.
    # The band makes cycling TEMPERATURE-driven — sharp edges at
    # target − offset — and the #569 default of 60 s is below the safe
    # restart floor for compressor head-pressure equalisation. The
    # configured value still wins when it is stricter, and a disengaged
    # band keeps the configured window untouched. CLIMATE-ONLY: resistive
    # switch heaters (Phase 2) cycle safely and keep their own window.
    _COMFORT_MIN_OFF_FLOOR_S = 180

    @property
    def min_off_seconds(self) -> int:
        base = int(getattr(self, "_min_off_configured", 60))
        if self.comfort_state != "disengaged":
            return max(base, self._COMFORT_MIN_OFF_FLOOR_S)
        return base

    @min_off_seconds.setter
    def min_off_seconds(self, value: Any) -> None:
        self._min_off_configured = int(value)

    # ── (#1323) heat or cool by the outdoor outlook ────────────────────
    #: Outlook (°C, the mean of the next day) under which the unit heats and
    #: over which it cools. Between the two nothing changes: the dead band.
    SEASON_HEAT_BELOW_C = 15.0
    SEASON_COOL_ABOVE_C = 22.0
    #: A change of season waits a day — unless the outlook is past the
    #: other threshold by this much, which is a clear flip.
    SEASON_MIN_DWELL_S = 86400.0
    SEASON_CLEAR_MARGIN_C = 3.0

    @property
    def hvac_mode(self) -> str:
        """The mode SEM sets when it turns the unit on. With ``by_forecast``
        it is the season in force, or ``by_forecast`` itself while no
        season is known (the unit then waits, unless it is too cold)."""
        if self._hvac_setting == HVAC_BY_FORECAST:
            if self._season_mode is not None:
                return self._season_mode
            # No season known and no outlook to pick one from. A house that
            # is too cold is heated all the same; anything else waits.
            return "heat" if self.comfort_state == "forced" else HVAC_BY_FORECAST
        return self._hvac_setting

    @hvac_mode.setter
    def hvac_mode(self, value: Any) -> None:
        self._hvac_setting = str(value or "cool")

    @property
    def hvac_setting(self) -> str:
        """What the user picked: a fixed mode, or ``by_forecast``."""
        return self._hvac_setting

    def update_season(self, outlook_c: Optional[float],
                      now: Optional[datetime] = None) -> Optional[str]:
        """Pick heat or cool from the outdoor outlook. Returns the season
        in force (None: none decided yet). Pure of any write — the device
        only reports its mode; layer 3 sends it with the next start.

        Not ``by_forecast``: nothing happens. No outlook: the season in
        force stays. The first reading decides by the middle of the dead
        band. After that the season changes only past the other threshold,
        only while the unit is off, and only after a day in the present
        one — or at once when the outlook is clearly past it.
        """
        self.outdoor_outlook_c = outlook_c
        if self._hvac_setting != HVAC_BY_FORECAST:
            return None
        if outlook_c is None:
            return self._season_mode
        now = now or datetime.now()
        if self._season_mode is None:
            middle = (self.SEASON_HEAT_BELOW_C + self.SEASON_COOL_ABOVE_C) / 2.0
            # a unit already heating a too-cold house stays in that mode
            self._season_mode = ("heat" if outlook_c < middle or self.is_active
                                 else "cool")
            self._season_since = now
            return self._season_mode
        if self._season_mode == "heat":
            want, past = "cool", outlook_c - self.SEASON_COOL_ABOVE_C
        else:
            want, past = "heat", self.SEASON_HEAT_BELOW_C - outlook_c
        if past <= 0.0 or self.is_active:
            return self._season_mode
        dwelt = (self._season_since is None
                 or (now - self._season_since).total_seconds()
                 >= self.SEASON_MIN_DWELL_S)
        if dwelt or past >= self.SEASON_CLEAR_MARGIN_C:
            _LOGGER.info("%s: outdoor outlook %.1f °C — now %s",
                         self.name, outlook_c, want)
            self._season_mode = want
            self._season_since = now
        return self._season_mode

    @property
    def start_refusal(self) -> Optional[str]:
        """(#1323) ``by_forecast`` with no outlook ever read: SEM does not
        guess a season, so layer 1 does not start the unit."""
        if (self._hvac_setting == HVAC_BY_FORECAST and self._season_mode is None
                and self.comfort_state != "forced"):
            # its own reason: no thermometer is broken, the season is not
            # known yet. Too cold is never refused — the floor heats.
            return "season"
        return None

    def season_memo(self) -> Optional[Dict[str, Any]]:
        """(#1323) The season in force and when it began, to store — or None."""
        if self._hvac_setting != HVAC_BY_FORECAST or self._season_mode is None:
            return None
        return {"mode": self._season_mode,
                "since": self._season_since.isoformat()
                if self._season_since is not None else None}

    def restore_season(self, memo: Any) -> bool:
        """(#1323) Take up the stored season after a restart or a rebuild,
        so the dead band and the day's dwell go on where they were. Only
        while no season is in force; a bad memo is no memo."""
        if (self._hvac_setting != HVAC_BY_FORECAST or self._season_mode is not None
                or not isinstance(memo, dict)
                or memo.get("mode") not in ("heat", "cool")):
            return False
        self._season_mode = memo["mode"]
        try:
            self._season_since = datetime.fromisoformat(str(memo.get("since")))
        except (TypeError, ValueError):
            self._season_since = None
        return True

    @property
    def comfort_limit(self) -> float:
        """The band's limit. (#1323) With ``by_forecast`` the typed limit
        is mirrored to the side the season in force defends (below the
        target when heating, above it when cooling), so one band serves
        the whole year."""
        raw = float(getattr(self, "_comfort_limit_set", 0.0) or 0.0)
        target = float(getattr(self, "comfort_target", 0.0) or 0.0)
        if raw and target and self._hvac_setting == HVAC_BY_FORECAST:
            # no season yet reads as heating: "too cold" must still be seen
            gap = abs(raw - target)
            return target + gap if self._season_mode == "cool" else target - gap
        return raw

    @comfort_limit.setter
    def comfort_limit(self, value: Any) -> None:
        self._comfort_limit_set = float(value or 0.0)

    def comfort_preheat_supported(self) -> bool:
        """(#1081) Not offered. The setpoint write-back is fixed (the unit's
        own setpoint is remembered and put back), but a pre-heat run heats to
        Keep at + Extra and this unit's band IS its own setpoint: the unit
        holds the setpoint SEM writes (the configured one, or its own), never
        the top. Offering it needs SEM to write the top as the setpoint."""
        return False

    def _comfort_direction(self) -> str:
        if self._hvac_setting == HVAC_BY_FORECAST:
            # the season itself, not ``hvac_mode``: that one asks the band
            return "cool" if self._season_mode == "cool" else "heat"
        return "cool" if self.hvac_mode == "cool" else "heat"

    def _comfort_anchor_c(self) -> float | None:
        """(#705, Azlinon) The thermostat's live setpoint in °C, or None.

        ``temperature`` for single-setpoint units; range units expose
        ``target_temp_high``/``_low`` — the side this device's direction
        defends (cool holds the high bound, heat the low). Attributes
        carry no unit — like ``current_temperature`` they are in the
        install's display unit.
        """
        if not self.entity_id or not self.hass:
            return None
        state = self.hass.states.get(self.entity_id)
        if state is None:
            return None
        attrs: dict[str, Any]
        attrs = state.attributes or cast("dict[str, Any]", {})
        raw = attrs.get("temperature")
        if raw is None:
            raw = attrs.get("target_temp_high"
                            if self._comfort_direction() == "cool"
                            else "target_temp_low")
        return self._attribute_temp_c(raw)

    @property
    def own_temperature_entity_id(self) -> str | None:  # type: ignore[override]  # a property may stand for the plain attribute
        return self.entity_id or None

    def _comfort_fallback_reading(self) -> float | None:
        """Zero-config thermometer: the climate entity's own reading, via the
        one device-temperature owner (#1380)."""
        from .temperature import read_device_temperature
        return read_device_temperature(self.hass, self)

    def adopt_if_running(self) -> bool:
        """(#559) Re-own a climate unit that SEM is running at (re-)registration.

        After a restart SEM's internal state is IDLE while the AC it turned on
        is still cooling. A climate entity reports its active mode as the
        state (``cool``/``heat``/…), or ``off`` when idle.

        We only adopt when the entity's state matches **our** configured
        ``hvac_mode`` — i.e. the unit is running in the mode SEM would have set.
        A unit the user has manually put into a *different* mode (e.g. ``heat``
        while we manage ``cool``) is left alone: adopting it would let a later
        ``deactivate()`` send ``hvac_mode: off`` and kill the user's manual run.
        """
        if not self.entity_id or not self.hass or self.is_active:
            return False
        state = self.hass.states.get(self.entity_id)
        if not state or state.state != self.hvac_mode:
            return False
        self._status.state = DeviceState.ACTIVE
        self._status.current_consumption_w = self.rated_power
        self._status.allocated_power_w = self.rated_power
        self._status.last_activated = datetime.now()
        self._last_activated = self._status.last_activated  # (#644) unified clock
        owned = self._adopt_ownership()  # (#779) gated, in one place
        _LOGGER.info(
            "%s: climate %s was %s at registration — belief adopted, %s",
            self.name, self.entity_id, state.state,
            "re-owned as active" if owned
            else f"left to the user (mode {self.control_mode.value})",
        )
        return True

    def observed_on(self) -> bool | None:
        """(arc) A climate unit counts as "on" for reconciliation only when it's
        in the mode SEM drives it in. A user switching it to a *different* active
        mode (SEM=cool → user picks heat/fan) reads as OFF from SEM's view, so
        the reconciler stops crediting SEM's goal and won't fight the manual
        change — mirroring adopt_if_running's ``state == hvac_mode`` check."""
        if not self.entity_id or not self.hass:
            return None
        state = self.hass.states.get(self.entity_id)
        if not state or state.state in ("unavailable", "unknown", None):
            return None
        return str(state.state).lower() == str(self.hvac_mode).lower()

    async def activate(self, available_watts: float) -> float:
        if not self.entity_id:
            return 0.0

        # Anti-flicker: minimum off time — the UNIFIED clock (#644): the
        # base-layer epoch survives rediscovery rebuilds via the transplant.
        if self._last_deactivated:
            elapsed = (datetime.now() - self._last_deactivated).total_seconds()
            if elapsed < self.min_off_seconds:
                return 0.0

        if self.hvac_mode == HVAC_BY_FORECAST:
            # (#1323) no season decided yet: nothing to send
            return 0.0

        # (#1081) the setpoint the unit shows NOW, before the mode switch can
        # move it; remembered once the setpoint write below goes out
        if self.target_temperature is not None:
            self._sp_begin(self.entity_id, self.target_temperature)

        # Set the mode first. If THIS fails the unit never turned on — report
        # ERROR and bail.
        try:
            sent = await self.send("climate", "set_hvac_mode", {"entity_id": self.entity_id, "hvac_mode": self.hvac_mode})
        except Exception as e:
            self._sp_pending = None
            _LOGGER.error("Failed to activate %s: %s", self.name, e)
            self._status.state = DeviceState.ERROR
            self._status.error_message = str(e)
            return 0.0
        if not sent:
            self._sp_pending = None
            return 0.0   # (#1409) withheld: the unit did not turn on

        # The mode is committed — the unit is now ON. Mark ACTIVE *before* the
        # optional setpoint write so a set_temperature failure can't leave us
        # thinking the unit is idle (which would re-issue set_hvac_mode every
        # cycle — the unit would run uncontrolled). B1.
        self._status.state = DeviceState.ACTIVE
        self._status.current_consumption_w = self.rated_power
        self._status.allocated_power_w = self.rated_power
        self._status.last_activated = datetime.now()
        self._last_activated = self._status.last_activated  # (#644) unified clock
        self._status.activation_count += 1

        if self.target_temperature is not None:
            try:
                # (#1396) capped at the unit's range, sent directly
                sent = await self.sp_send_capped(
                    "climate", self.entity_id, self.target_temperature)
                self._sp_commit("climate", self.entity_id,
                                self._sp_capped(self.entity_id, self.target_temperature),
                                bool(sent))
            except Exception as e:
                self._sp_pending = None
                # Non-fatal: the unit is running in the right mode, only the
                # comfort setpoint didn't take. Stay ACTIVE.
                _LOGGER.warning(
                    "%s: set hvac_mode but not target temperature: %s",
                    self.name, e,
                )

        if self.target_temperature is not None:
            _LOGGER.info(
                "Activated climate device %s → %s @ %.1f°C (%dW)",
                self.name, self.hvac_mode, self.target_temperature,
                self.rated_power,
            )
        else:
            _LOGGER.info(
                "Activated climate device %s → %s (%dW)",
                self.name, self.hvac_mode, self.rated_power,
            )
        return self.rated_power

    async def deactivate(self) -> None:
        if not self.entity_id:
            return

        # Anti-flicker: minimum on time — the UNIFIED clock (#644).
        if self._last_activated:
            elapsed = (datetime.now() - self._last_activated).total_seconds()
            if elapsed < self.min_on_seconds:
                return

        # (#1081) the setpoint the unit had goes back BEFORE it is turned off:
        # while it runs its setpoint can be read and written. A failed or
        # withheld write keeps the memo; the coordinator's sweep tries again.
        await self.sp_restore("setpoint restored")
        try:
            if not await self.send("climate", "set_hvac_mode",
                                   {"entity_id": self.entity_id, "hvac_mode": "off"}):
                return   # (#1409) withheld: still on, so still believed on
            self._status.state = DeviceState.IDLE
            self._status.current_consumption_w = 0.0
            self._status.allocated_power_w = 0.0
            self._status.last_deactivated = datetime.now()
            self._last_deactivated = self._status.last_deactivated  # (#644) unified clock
            _LOGGER.info("Deactivated climate device %s", self.name)
        except Exception as e:
            _LOGGER.error("Failed to deactivate %s: %s", self.name, e)
            self._status.state = DeviceState.ERROR
            self._status.error_message = str(e)

    async def adjust_power(self, available_watts: float) -> float:
        # Climate devices are on/off only — no proportional adjustment.
        if self.is_active:
            return self.get_current_consumption()
        return 0.0

    def to_dict(self) -> Dict[str, Any]:
        d = super().to_dict()
        d.update({
            "hvac_mode": self.hvac_mode,
            # (#1323) what the user picked, and the outlook the season reads
            "hvac_setting": self.hvac_setting,
            "outdoor_outlook_c": self.outdoor_outlook_c,
            "target_temperature": self.target_temperature,
        })
        return d


# (#940) The four session-start mechanisms, named once. ``start_session``
# is an elif CHAIN and exactly one of these fires; which one is a property
# of the config, and three separate places used to re-derive it by hand.
SESSION_START_NONE = ""
SESSION_START_SERVICE = "start_service"
SESSION_START_CHARGE_MODE = "charge_mode"
SESSION_START_STOP_ENTITY = "start_stop_entity"
SESSION_START_CHARGER_SERVICE = "charger_service"


class CurrentControlDevice(ControllableDevice):
    """Variable-current device (EV chargers).

    Power is proportionally adjusted based on available surplus.
    Supports multi-phase charging with configurable current limits.
    """


    @property
    def _session_active(self) -> bool:
        return bool(self.__dict__.get("_session_active_flag", False))

    @_session_active.setter
    def _session_active(self, value: bool) -> None:
        # (#1163) Every way a session starts passes here, so a start voids
        # any dead-man's OFF still waiting or resending.
        if value:
            self._deadman_gen = getattr(self, "_deadman_gen", 0) + 1
        self.__dict__["_session_active_flag"] = bool(value)

    def __init__(
        self,
        hass: HomeAssistant,
        device_id: str,
        name: str,
        priority: int = 5,
        min_current: float = 6.0,
        max_current: float = 32.0,
        phases: int = 3,
        voltage: float = 230.0,
        entity_id: Optional[str] = None,
        power_entity_id: Optional[str] = None,
        current_entity_id: Optional[str] = None,
        charger_service: Optional[str] = None,
        charger_service_entity_id: Optional[str] = None,
        min_power_change_interval: float = 30.0,
    ) -> None:
        min_power = min_current * phases * voltage
        super().__init__(
            hass, device_id, name, priority, min_power,
            entity_id, power_entity_id,
        )
        self.min_current = min_current
        self.max_current = max_current
        self.phases = phases
        self.voltage = voltage
        self.current_entity_id = current_entity_id
        #: (#976) Whether a 0 A write to the current entity is a PAUSE (most
        #: number entities) or a PERSISTED LIMIT the charge point keeps until
        #: it is replaced — a lockout, not a stop. The builder knows which
        #: integrations do that; this layer only knows the flag.
        self.zero_amps_parks_a_limit = False
        self._zero_refused_logged = False
        # #523 (RienduPre): a valid HA service is always ``domain.service``.
        # A junk value with no dot (his Wallbox config carried a stray
        # ``charger_service='0'`` — a leftover that even propagated to a
        # sibling whose own config was None) used to reach the service
        # branch and crash ``domain, service = charger_service.split('.', 1)``
        # with "not enough values to unpack" on EVERY 10 s cycle, blocking
        # current control even though a perfectly good ``current_entity_id``
        # number was configured. Treat a dot-less service as absent so
        # control correctly falls through to the number entity. Guards all
        # three split sites (set_current / start / stop) at once.
        if isinstance(charger_service, str) and "." not in charger_service:
            if charger_service.strip():
                _LOGGER.warning(
                    "%s: ignoring invalid charger_service %r (not a "
                    "'domain.service') — using entity control instead",
                    name, charger_service,
                )
            charger_service = None
        self.charger_service = charger_service
        self.charger_service_entity_id = charger_service_entity_id
        # #546 — failsafe handling (managed-neutralize, default). SEM arms a
        # LONG non-tripping failsafe that overwrites the box's short built-in one
        # (which can't be disabled over UDP on a real P30). Set False
        # (``keba_arm_failsafe``) for boxes that CAN disable it at the charger
        # (evcc-style) — then a Repair guides the user. ``steady_failsafe``
        # (default on) controls persistence of the managed failsafe.
        self.arm_failsafe_enabled: bool = True
        self.steady_failsafe: bool = True
        # #546 — HA entity reporting the LIVE offered current (e.g.
        # sensor.keba_p30_max_current). Service-controlled chargers (KEBA) have
        # no in-SEM live-offer value — ``max_current`` is the static config cap.
        # Plumbed from the ``ev_current_sensor`` config; read by the
        # EV-OFFER-PROBE (observe-only). "" = no live source (probe shows "?").
        self.current_sensor_entity_id: str = ""
        # #548 — HA entity reporting the charger's STATUS enum (e.g.
        # sensor.wallbox_pulsar_status). For status-rich chargers (Wallbox)
        # this is authoritative for "is it actually charging?" — the cloud
        # power reading lags ~90 s, so a power-only ``actual_charging`` makes
        # the reconciler wrongly read "converged" and stop re-issuing the
        # stop (OFF mode never takes). The adapter reads this enum directly.
        # Plumbed from the ``ev_charging_sensor`` config; "" = power-only.
        self.charging_status_entity: str = ""
        self.service_param_name: str = "current"  # Overridden per integration (#82)
        self.service_device_id: Optional[str] = None  # For Easee/Zaptec device_id
        # (#1376) True once SEM could tell whether ``charger_service`` sets a
        # whole site's current (``_settle_charger_service``)
        self._charger_service_settled: bool = False
        # (#1054) static fields the current service needs beside the amps —
        # e.g. a service that takes the box's own name in a name field.
        # Set from the ``ev_charger_service_data`` the crawler offered.
        self.service_extra_data: Dict[str, Any] = {}
        # (#1015) Phases set by one current per phase. Wired by the builder
        # (``wire_phase_service``) when the charger's integration offers such
        # a service; ``phase_target`` is the phase choice the sequencer made
        # (None = never asked, so the plain current service is used and
        # nothing changes for this charger).
        self.phase_service: Optional[str] = None
        self.phase_fields: tuple[Any, ...] = ()
        self.phase_readback_entity: Optional[str] = None
        self.phase_target: Optional[int] = None
        self._phase_written: Optional[int] = None
        # The charger's OWN limit caps the per-phase one. True only while SEM
        # knows it stands at the maximum; any stop or plain write clears it,
        # and the next per-phase write restores it.
        self._own_limit_lifted: bool = False
        self.needs_pilot_cycle: bool = False  # True = disable/enable cycle for session start
        self.global_services: bool = True  # True = services don't need entity_id (KEBA-style)
        # Start/stop control — per-integration (#82)
        # Entities: switch/button/select entity_ids for start/stop
        # (#804) Assigned through the property below, which refuses a
        # device-restart entity from ANY caller — config, discovery, retry.
        self._reboot_entity_refused: bool = False
        #: (#804) The "nothing opened the contactor" warning is a standing
        #: FACT about the configuration, not an event: said once per device,
        #: not once per cycle for the life of the session.
        self._no_stop_warned: bool = False
        self._start_stop_entity: Optional[str] = None  # switch or button entity
        self._charge_mode_entity: Optional[str] = None  # select (go-e, OpenWB)
        self.charge_mode_start: Optional[str] = None  # select option for "start"
        self.charge_mode_stop: Optional[str] = None  # select option for "stop"
        # Service-based start/stop (Easee action_command)
        self.start_service: Optional[str] = None  # e.g. "easee.action_command"
        self.start_service_data: Optional[Dict[str, Any]] = None  # e.g. {"action_command": "resume"}
        self.stop_service: Optional[str] = None
        self.stop_service_data: Optional[Dict[str, Any]] = None
        self._current_setpoint: float = 0.0
        # #392: monotonic timestamp of the last successful write to the
        # device's current-control surface. Used by _set_current to decide
        # whether to skip a same-value write (recent) or force a heartbeat
        # refresh (interval elapsed).
        self._last_write_at: float = 0.0
        # #462 follow-up: consecutive set-current failures → Repair issue
        # at 3 (cleared on the next successful write).
        self._actuation_failures: int = 0
        self._actuation_repair_raised: bool = False
        # (#945) An enable switch that cannot be commanded is NOT a rejected
        # command — it is the absence of a readable entity, which every HA
        # restart produces for as long as the charger's integration takes to
        # load. It gets a WALL-CLOCK hold of its own instead of borrowing the
        # 3-strike counter above, which at a 10 s cycle is 30 seconds.
        self._enable_blocked_since: Optional[float] = None
        self._enable_blocked_repair_raised: bool = False
        #: (#945 round 2) Seconds of BAD time this episode has accumulated —
        #: a leaky bucket, filled while SEM is asserting the enable surface
        #: and not getting it, drained one-for-one while it is fine.
        #:
        #: Neither a cycle count nor a wall clock survives contact with real
        #: chargers. A cycle count is a promise about the coordinator's
        #: interval (the #945 bug). A "since" timestamp retired by one good
        #: cycle makes an OSCILLATING switch — the #536 Eco-Smart fault this
        #: surface exists for — unreportable forever, and churns any standing
        #: notice once per blip. And a "since" timestamp retired only by a
        #: sustained good run counts the good time as fault time: a healthy
        #: switch that goes ``unavailable`` for one cycle every 200 s (a
        #: cloud charger's routine poll failure) reaches the verdict at the
        #: same speed as a dead one. Only bad time may buy a verdict.
        self._enable_blocked_for: float = 0.0
        #: Cycle stamp of the last enable-surface observation, so the bucket
        #: integrates WALL time and cannot be outrun by a fast interval.
        self._enable_last_at: Optional[float] = None
        #: (#945 round 2) Which sentence the standing notice carries, so a
        #: surface whose fault CHANGES (an absent switch that comes back and
        #: then refuses to hold) is re-filed with the truth instead of
        #: keeping the first diagnosis forever.
        self._enable_blocked_error: Optional[str] = None
        # #485 H5: whether this instance has cleared a possible STALE
        # persistent Repair left by a previous device instance.
        self._stale_repair_checked: bool = False
        self._session_active: bool = False
        #: (#935) True while SEM is the reason this box is refusing to charge
        #: — a park or a stop SEM itself issued. Read at teardown, so SEM can
        #: hand a box back that it, and only it, told to say no.
        self._sem_parked: bool = False
        # #553 — SEM's belief that the KEBA runaway-cap energy target is
        # armed (set by stop_session, cleared by start_session). Surfaced in
        # the diagnose service's ev_actuation block.
        self._idle_guard_armed: bool = False
        self._min_power_change_interval = min_power_change_interval

    @property
    def device_type(self) -> DeviceType:
        return DeviceType.CURRENT_CONTROL

    def _is_reboot_entity(self, entity_id: str) -> bool:
        """(#804) The saved-config twin of the discovery rule. HA's own
        ``restart`` device class first — it says the same thing in every
        language — then the words, for integrations that declare no class."""
        device_class = None
        try:
            attrs = getattr(self.hass.states.get(entity_id), "attributes", None)
            if isinstance(attrs, dict):
                device_class = attrs.get("device_class")
        except Exception:  # noqa: BLE001 — a probe, never fatal
            device_class = None
        return names_a_reboot(entity_id, device_class)

    def _refuse_reboot(self, entity_id: Optional[str], role: str) -> bool:
        if not entity_id or not self._is_reboot_entity(entity_id):
            return False
        if not self._reboot_entity_refused:
            self._reboot_entity_refused = True
            _LOGGER.warning(
                "%s: %s restarts the charger, so SEM will not use it as the "
                "%s — pressing it would reboot the box, not start the car. "
                "Name the entity that starts and stops charging under "
                "Configuration → EV chargers (#804).",
                self.name, entity_id, role)
        return True

    @property
    def charge_mode_entity(self) -> Optional[str]:
        return self._charge_mode_entity

    @charge_mode_entity.setter
    def charge_mode_entity(self, entity_id: Optional[str]) -> None:
        if self._refuse_reboot(entity_id, "charge-mode control"):
            self._charge_mode_entity = None
            return
        self._charge_mode_entity = entity_id

    @property
    def start_stop_entity(self) -> Optional[str]:
        return self._start_stop_entity

    @start_stop_entity.setter
    def start_stop_entity(self, entity_id: Optional[str]) -> None:
        """(#804) The one door for the charger's start/stop entity, so a
        device RESTART cannot come through any of them.

        @HorizonKane's stored config named ``button.…_neustart`` — detection
        had matched "start" inside the German word for restart — and SEM
        pressed it to resume charging, rebooting the charger each time. The
        word rule is also applied at discovery; here it covers what is
        already SAVED, which no detection fix reaches. Refusing leaves the
        charger with no start/stop surface, which is the truth, and the
        #627 repair then says so.
        """
        if self._refuse_reboot(entity_id, "charger's start/stop control"):
            self._start_stop_entity = None
            return
        self._start_stop_entity = entity_id

    def _discrete_contactor_surfaces(self) -> tuple[Any, ...]:
        """(#940) ``(can_open, can_close)`` — has SEM a DISCRETE mechanism
        for this charger, in each direction?

        DISCRETE means the command flips a contactor surface — a start/stop
        switch, a charge-mode select, a brand start/stop service, a brand
        ``enable``/``disable`` — rather than riding the current number. The
        distinction is the whole of #940: a 0 A write is a pilot-signal
        pause the charger's own firmware interprets, while these four are
        SEM opening and closing a relay, and a relay has a wear budget.

        This is the same dispatch list ``start_session`` / ``stop_session``
        / ``ChargerAdapter.ensure_enabled`` walk, read ONCE so its two
        consumers — ``can_stop_charging`` (#627, the open side plus the 0 A
        fallback) and ``contactor_surface`` (#940, either side) — cannot
        drift from it or from each other when a brand is added.
        """
        can_open = can_close = False
        if self.stop_service:
            can_open = True
        if self.start_service:
            can_close = True
        if self.charge_mode_entity:
            if self.charge_mode_stop:
                can_open = True
            if self.charge_mode_start:
                can_close = True
        if self.start_stop_entity:
            can_close = True
            # (#804) A BUTTON only closes. #804 B4a routes a button
            # charger's stop through the current write — there is no press
            # that opens the contactor — so claiming the open side here was
            # the #627 mutual delegation all over again: ``stop_session``
            # deferred to the current write, ``_set_current(0)`` skipped it
            # because the number's own minimum is 6 A, and the capability
            # probe said SEM could stop a box nothing could stop. The anti-
            # cycle floor still counts the press: it reads BOTH sides.
            if str(self.start_stop_entity).split(".", 1)[0] != "button":
                can_open = True
        if self.charger_service:
            domain = str(self.charger_service).split(".", 1)[0]
            try:
                if self.hass.services.has_service(domain, "disable"):
                    can_open = True
                if self.hass.services.has_service(domain, "enable"):
                    can_close = True
            except Exception:  # noqa: BLE001 — capability probe, never raise
                pass
        return can_open, can_close

    # ── #940 — which mechanism IS the session start? ────────────────────
    #
    # ``start_session`` is an elif CHAIN: exactly one of four mechanisms
    # fires, and which one is a property of the config, not of the caller.
    # ``ChargerAdapter.ensure_enabled`` writes the start/stop entity — and
    # used to conclude from that write that the SESSION was open
    # (``_session_active = True``, #536). On a charger whose start is a
    # charge-mode select or a brand service, that conclusion is false, and
    # it is the flag ``command_current`` reads to decide whether to call
    # ``start_session`` at all. The brand's start was therefore NEVER sent
    # on the transition cycle — because on that cycle the enable switch is
    # off (SEM's own stop left it so), which is exactly when the reconciler
    # prepends the ENABLE that sets the flag. The box stayed on its stop
    # mode, dropped the switch again, and SEM re-asserted it five times and
    # then filed "enable switch will not stay on" against healthy hardware.
    # The answer lives HERE, once, so the chain and its readers cannot
    # drift — the same rule ``_discrete_contactor_surfaces`` follows.
    def session_start_mechanism(self) -> str:
        """(#940) Name the ONE branch ``start_session`` will dispatch.

        Returns one of the ``SESSION_START_*`` constants; ``""`` when the
        charger has no session-start mechanism at all (a bare current
        number — the start rides the amp write)."""
        if self.start_service:
            return SESSION_START_SERVICE
        if self.charge_mode_entity and self.charge_mode_start:
            return SESSION_START_CHARGE_MODE
        if self.start_stop_entity:
            return SESSION_START_STOP_ENTITY
        if self.charger_service:
            return SESSION_START_CHARGER_SERVICE
        return SESSION_START_NONE

    def stop_select(self) -> Optional[tuple[Any, ...]]:
        """(#1474) ``(entity, option)`` when ``stop_session`` stops this
        charger by writing its charge-mode select, else None.

        The same order ``stop_session`` walks: a stop service goes first, so
        a charger with one is not stopped by the select. ``stop_session``
        reads this too, so the stop and the check of the stop cannot
        disagree."""
        if self.stop_service:
            return None
        if self.charge_mode_entity and self.charge_mode_stop:
            return (self.charge_mode_entity, self.charge_mode_stop)
        return None

    def enable_entity_is_session_start(self) -> bool:
        """(#940) True when asserting the enable surface IS starting the
        session — i.e. ``start_session`` would send the very same
        ``turn_on`` / ``press`` to the very same entity.

        Only then may ``ensure_enabled`` claim the session, and only then
        is claiming it a service: for a ``button.`` surface a second press
        is not idempotent, which is why #536/#804 latched in the first
        place."""
        return (self.session_start_mechanism()
                == SESSION_START_STOP_ENTITY)

    def _start_switch_reads_running(self) -> bool:
        """(#976) The start/stop switch already shows a running session.

        A start then has nothing left to do, and it is not always harmless
        to send: a charge-control switch can be on exactly while the box's
        transaction runs, with a turn_on that asks for a NEW transaction —
        which the box refuses ("Rejected"), and its integration reports each
        refusal as a notification. The reconciler's #536 ENABLE fires only on
        ``off``; this is the other half of that rule.

        Only a definite running state from a switch that reports its device
        counts: ``on``, or ``off`` for a switch named for the pause (#1042).
        Anything unreadable still sends, as before, and so does a switch
        with ``assumed_state`` (an optimistic template / REST / command-line
        switch): its state may only echo SEM's last command."""
        ent = str(self.start_stop_entity or "")
        if not ent.startswith(("switch.", "input_boolean.")) or self.hass is None:
            return False
        try:
            st = self.hass.states.get(ent)
            if st is None or reads_running(self.hass, ent, st.state) is not True:
                return False
            return not (getattr(st, "attributes", None) or {}).get("assumed_state")
        except Exception:  # noqa: BLE001 — a read never costs a start
            return False

    @property
    def contactor_surface(self) -> bool:
        """(#940) True when SEM's own start or stop flips a relay.

        A charger whose only control surface is the current number
        degrades gracefully under a flapping decision — it rides the amp
        ladder and the reconciler's holds, and a 0 A write is a pause, not
        a contactor cycle. One with a switch / select / service surface has
        nothing between the decision and the relay, so it is the one that
        gets the anti-cycle dwell (``CONTACTOR_MIN_ON_S`` /
        ``CONTACTOR_MIN_OFF_S`` in ``charger_reconciler``).
        """
        return any(self._discrete_contactor_surfaces())

    def _zero_amps_would_lock(self) -> bool:
        """(#976) A 0 A write here parks a limit the charge point keeps —
        it is not a pause. Unset means unknown → treated as a pause."""
        if bool(getattr(self, "zero_amps_parks_a_limit", False)):
            return True
        # (#1015) Phases set by one current per phase: the charger's own
        # limit caps the per-phase one, so 0 A parked there outlives the
        # stop — the next start sets only the per-phase limit and the car
        # gets nothing. The stop is the charger's own stop.
        return self._phases_by_current()

    def _phases_by_current(self) -> bool:
        """The per-phase service is this charger's current control now."""
        return (isinstance(getattr(self, "phase_service", None), str)
                and getattr(self, "phase_target", None) in (1, 3))

    def can_stop_charging(self) -> bool:
        """Whether SEM has ANY mechanism that can actually open the contactor.

        #627. ``stop_session`` walks four brand mechanisms and, if none is
        configured, falls through to ``_set_current(0)`` — and its warning
        says so ("relying on _set_current(0) alone"). But #487 taught
        ``_set_current`` to SKIP the write when the control number's own
        ``min`` is above 0, because HA core rejects out-of-range writes:
        "the actual stop is the adapter's job". Each layer defers to the
        other, so on a charger configured with *only* a ``number.*`` current
        entity whose min is 6 A, **nothing stops it at all**. onkelfu's
        install commanded STOP 130 consecutive times while the car pulled
        4.1 kW — 3.5 kW of it out of the house batteries — and SEM logged a
        warning at counts 3, 12 and 60, then went quiet.

        A capability that is asserted rather than checked is the same shape
        as the bug: the reconciler believed the stop was taking because
        nothing told it otherwise. So the capability is computed here, from
        the same fields ``stop_session`` actually dispatches on, and the
        reconciler surfaces it instead of counting.
        """
        if self._discrete_contactor_surfaces()[0]:
            return True
        # Last resort: a 0 A write, which only stops the car if the control
        # entity can express 0.
        return self._zero_write_can_stop()

    def _zero_write_can_stop(self) -> bool:
        """Can a 0 A write actually stop this charger?

        The exact predicate that made the write unreachable in #627 —
        ``_bound_to_entity_range``'s skip flag — plus #976's persisted-limit
        refusal. Kept apart from ``can_stop_charging`` because the button
        branch of ``stop_session`` rides THIS question alone: a press cannot
        open a contactor, so "some other surface could" is no answer for it.
        """
        entity = self.current_entity_id or self.charger_service_entity_id
        if not entity:
            return False
        # (#976) …and never where 0 A parks a persisted limit: without a
        # discrete stop surface this charger cannot be stopped, and the #627
        # Repair says so — its fix is the start/stop switch.
        if self._zero_amps_would_lock():
            return False
        try:
            _bounded, skip = self._bound_to_entity_range(entity, 0)
        except Exception:  # noqa: BLE001
            return True  # unknown → don't cry wolf
        return not skip

    # Dynamic 1p/3p phase switching lived here until #659:
    # ``check_phase_switch`` + ``_set_phases``, plus the ``min_phases`` /
    # ``max_phases`` / ``phase_switch_entity`` / hysteresis fields. The
    # implementation looked complete — switch- and number-entity actuation,
    # up/down hysteresis, min_power_threshold recomputation — and it could
    # never run, dead on two independent axes:
    #
    #   * No production caller. The only one there ever was, the legacy
    #     ``_execute_ev_control``, was deleted as dead in 561e28a
    #     (2026-06-22), which also removed the method's unit tests. What
    #     remained were two ``AsyncMock`` assignments in test fixtures.
    #   * No way to configure it. ``phase_switch_entity`` was written
    #     nowhere outside this file — not in config_flow.py, __init__.py,
    #     services.yaml or the config card. It was always None, so the very
    #     first line returned early even if something had called it.
    #
    # This is the #219-shaped trap: a contributor answering a go-e/Wattpilot
    # 1p/3p request finds working-looking code, adds only the config key, and
    # ships switching that still never runs.
    #
    # To actually implement it: add the config key, call it from the live EV
    # actuation path (charger_adapters / ev_control), and test the
    # interplay with ``min_power_threshold`` — changing phases changes the
    # charger's minimum, which the budget logic reads. ``self.phases``,
    # ``watts_to_current`` and ``current_to_watts`` below are the live
    # surface and are unaffected.

    def watts_to_current(self, watts: float) -> float:
        """Convert watts to amperes."""
        return watts / (self.phases * self.voltage)

    def current_to_watts(self, current: float) -> float:
        """Convert amperes to watts."""
        return current * self.phases * self.voltage

    async def activate(self, available_watts: float) -> float:
        target_current = min(
            self.max_current,
            max(self.min_current, self.watts_to_current(available_watts))
        )
        return await self._set_current(target_current)

    async def deactivate(self) -> None:
        await self._set_current(0)
        self._status.state = DeviceState.IDLE
        self._status.current_consumption_w = 0.0
        self._status.allocated_power_w = 0.0
        self._current_setpoint = 0.0
        self._last_write_at = 0.0  # #392: reset heartbeat tracker on full stop
        # (#1015) after any stop the next start restores the charger's limit
        self._own_limit_lifted = False

    async def adjust_power(self, available_watts: float) -> float:
        if not self.is_active:
            return 0.0
        # Cooldown: skip adjustment if interval hasn't elapsed
        if not self._is_power_change_allowed():
            return self._status.current_consumption_w
        target_current = min(
            self.max_current,
            max(self.min_current, self.watts_to_current(available_watts))
        )
        return await self._set_current(target_current)

    def _bound_to_entity_range(
        self, entity_id: str, current: float,
    ) -> tuple[Any, ...]:
        """Bound a current command to the target number entity's range.

        Returns ``(bounded_current, skip_write)``. ``skip_write`` is
        True for a stop intent (``current <= 0``) on an entity whose
        minimum is above 0 — the write would be rejected by HA core's
        range validation before reaching the charger (#487), so the
        caller must rely on the adapter's stop mechanism instead.
        Unreadable entities/attributes leave the command untouched.
        """
        state = self.hass.states.get(entity_id) if entity_id else None
        attrs = getattr(state, "attributes", None)
        if not isinstance(attrs, dict):
            return current, False

        def _as_float(value: Any) -> float | None:
            # Real numerics/strings only — duck-typed mocks support
            # __float__ and would fabricate bounds.
            if isinstance(value, bool):
                return None
            if isinstance(value, (int, float)):
                return float(value)
            if isinstance(value, str):
                try:
                    return float(value)
                except ValueError:
                    return None
            return None

        ent_min = _as_float(attrs.get("min"))
        ent_max = _as_float(attrs.get("max"))

        if current <= 0:
            return current, bool(ent_min is not None and ent_min > 0)
        if ent_max is not None and current > ent_max:
            current = ent_max
        if ent_min is not None and current < ent_min:
            current = ent_min
        return current, False

    def effective_max_current(self) -> float:
        """Highest current SEM can ACTUALLY command — the configured
        ``max_current`` clamped to the control number entity's own max.

        A charger configured at 32 A whose ``number.*_max_charging_current``
        entity caps at 16 A can only be driven to 16 A. Resolving CHARGE_MAX
        to the hardware 32 A made the reconciler command 32, the device clamp
        to 16, and the two never converge → a perpetual false 'drift' that
        spammed ``WRITE 32A`` + ``clamping 32 A → 16 A`` every cycle (#536
        logs). Service-controlled chargers (KEBA) have no current entity, so
        this returns the configured max unchanged.
        """
        eff = float(self.max_current)
        ent = self.current_entity_id
        if not ent:
            return eff
        attrs = getattr(self.hass.states.get(ent), "attributes", None)
        if isinstance(attrs, dict):
            ent_max = attrs.get("max")
            if ent_max is not None and not isinstance(ent_max, bool):
                try:
                    eff = min(eff, float(ent_max))
                except (TypeError, ValueError):
                    pass
        return eff

    # ── (#1015) phases set by one current per phase ─────────────────────

    def _phase_shape_pending(self) -> bool:
        """A phase choice was made that the wire has not seen yet."""
        return (bool(self.phase_service) and self.phase_target in (1, 3)
                and self._phase_written != self.phase_target)

    def _phase_command(self, current: float) -> tuple[str, str, dict[str, int]] | None:
        """(domain, service, data) for ``current`` on the chosen phases, or
        None when this charger does not set phases by current, no choice was
        made yet, or ``current`` is a stop (a stop is never three zeros —
        a limit a box keeps would lock it, #976)."""
        if not self.phase_service or self.phase_target not in (1, 3):
            return None
        from ..coordinator.ev_phases import phase_currents
        amps = phase_currents(current, self.phase_target)
        if amps is None or len(self.phase_fields) != 3:
            return None
        domain, service = str(self.phase_service).split(".", 1)
        data: dict[str, Any]
        data = dict(zip(self.phase_fields, amps, strict=True))
        if self.service_device_id:
            data["device_id"] = self.service_device_id
        return domain, service, data

    async def _send_phase_shape(self, current: float) -> bool:
        """Send the per-phase currents through the one seam."""
        cmd = self._phase_command(current)
        if cmd is None:
            return False
        # The shape FIRST: it is the tighter limit. Only once it stands is
        # the charger's own limit raised to the maximum — never the other
        # way round, and never alone: a shape that was withheld or failed
        # leaves the charger's own limit exactly as it was.
        sent = await self.send(*cmd, why=f"{self.phase_target}-phase by current")
        if not sent:
            return False
        self._phase_written = self.phase_target
        self._settle_charger_service()
        if not self._own_limit_lifted and self.charger_service:
            # The charger's own limit was SEM's control before, and a stop
            # or anything else may have lowered it since. It caps the
            # per-phase limit, so it is restored whenever SEM cannot be sure.
            domain, service = self.charger_service.split(".", 1)
            lift = {**(self.service_extra_data or {}),
                    self.service_param_name: float(round(self.max_current))}
            if self.service_device_id:
                lift["device_id"] = self.service_device_id
            self._own_limit_lifted = bool(await self.send(
                domain, service, lift,
                why="restore the charger limit — phases by current"))
        return True

    async def switch_phases(self, phases: int) -> bool:
        """(#1015) Put the charger on ``phases`` (1 or 3) by per-phase
        currents. True when the command went to hardware; False when it was
        withheld (observer mode) or this charger cannot do it. The amps are
        the minimum: the sequencer switches with the charge stopped, and the
        next current command carries the same shape at its own value."""
        if not self.phase_service or phases not in (1, 3):
            return False
        self.phase_target = int(phases)
        amps = float(round(self.min_current))
        sent = await self._send_phase_shape(amps)
        if sent:
            # a real current write: the next command is compared with it
            self._current_setpoint = amps
            self._last_write_at = time.monotonic()
        return sent

    def phase_readback(self) -> Optional[int]:
        """Phases the box reports it took (1 or 3), or None when that cannot
        be read. None is "could not read", never "not switched"."""
        if not self.phase_readback_entity:
            return None
        st = self.hass.states.get(self.phase_readback_entity)
        if st is None:
            return None
        from ..consts.role_lexicon import PHASE_READBACK_ATTR_ENDINGS
        from ..coordinator.ev_phases import phases_from_readback
        return phases_from_readback(getattr(st, "attributes", None),
                                    PHASE_READBACK_ATTR_ENDINGS)

    #: (#1407) How long a found (or not found) set of phase sensors is kept
    #: before the registry is asked again: an integration that loads late,
    #: or a sensor the user turns on or off, is seen within this time.
    PHASE_LEGS_FOUND_S = 600.0
    PHASE_LEGS_MISSING_S = 60.0

    def _own_device_ids(self, reg: EntityRegistry) -> List[str]:
        """(#1407) The registry devices of this charger's own entities: the
        devices of its control, start/stop, status, power and offer
        entities, then the box's service device last (on some brands that
        is a whole site, #1376). Only entities this charger is set up with."""
        ids: List[str] = []
        for eid in (self.current_entity_id, self.start_stop_entity,
                    self.charging_status_entity, self.power_entity_id,
                    self.current_sensor_entity_id, self.entity_id):
            ent = reg.async_get(eid) if isinstance(eid, str) and eid else None
            dev = getattr(ent, "device_id", None)
            if isinstance(dev, str) and dev and dev not in ids:
                ids.append(dev)
        sdid = getattr(self, "service_device_id", None)
        if isinstance(sdid, str) and sdid and sdid not in ids:
            ids.append(sdid)
        return ids

    def _phase_leg_entities(self) -> Optional[tuple[Any, ...]]:
        """(#1407) This charger's own per-phase current sensors (phase 1, 2,
        3), or None when its device has no such three. Kept for a while,
        then asked again, so a sensor that comes or goes is followed."""
        now = time.monotonic()
        if now < getattr(self, "_phase_legs_until", 0.0):
            return getattr(self, "_phase_legs", None)
        found = None
        try:
            if self.hass is not None:
                from homeassistant.helpers import entity_registry as er
                from ..hardware_detection import phase_current_legs
                reg = er.async_get(self.hass)
                for dev_id in self._own_device_ids(reg):
                    found = phase_current_legs(
                        er.async_entries_for_device(reg, dev_id))
                    if found:
                        break
        except Exception:  # noqa: BLE001 — not found is "cannot read", asked again
            _LOGGER.debug("%s: phase current sensors not found", self.name,
                          exc_info=True)
            found = None
        self._phase_legs = found
        self._phase_legs_until = now + (
            self.PHASE_LEGS_FOUND_S if found else self.PHASE_LEGS_MISSING_S)
        return found

    def phase_leg_currents(self, others: Collection[Any] = ()) -> Optional[List[float]]:
        """(#1407) The current the charger measures on each phase, in A —
        whoever runs the charge, SEM or another system. None when the box
        has no such sensors or one of them gives no number: a missing phase
        may be the one the car uses. None too when one of ``others`` (the
        other chargers) reads one of the same sensors: a reading two
        chargers share says nothing about either (class 52)."""
        legs = self._phase_leg_entities()
        if not legs or self.hass is None:
            return None
        for other in others or ():
            reader = getattr(other, "_phase_leg_entities", None)
            theirs = reader() if callable(reader) else None
            if theirs and set(theirs) & set(legs):
                return None
        from ..coordinator.units import current_state_to_amps
        out: List[float] = []
        for eid in legs:
            amps = current_state_to_amps(self.hass.states.get(eid))
            if amps is None:
                return None
            out.append(amps)
        return out

    def _settle_charger_service(self) -> None:
        """(#1376) Before a write through ``charger_service``: is it a whole
        site's current limit (a service whose only current field is the
        site's, ``available_current``)? Then it is taken
        off and the charger's own current number is written instead — SEM
        never writes a site's limit (#804). The builder asks first; a
        service whose fields Home Assistant cannot tell yet (its
        services.yaml is read after start) is asked here, at each write,
        until it can tell — then never again."""
        if getattr(self, "_charger_service_settled", False) or not self.charger_service:
            return
        from ..hardware_detection import refuse_site_limit_service
        try:
            known = refuse_site_limit_service(self.hass, self, self.name)
        except Exception:  # noqa: BLE001 — unknown: asked again next write
            _LOGGER.debug("%s: charger service check failed", self.name,
                          exc_info=True)
            return
        self._charger_service_settled = known is not None

    def _select_amp_option(self, entity_id: str, amps: float) -> str:
        """(HA forum, a cloud charger) a current select may offer only some
        steps (8, 10, 12 … A or "16 A"): the largest offered option at or
        below ``amps`` — never above what SEM asked for. When the select's
        options cannot be read, or none is at or below, the plain amp string
        as before (the write then says whether the charger takes it)."""
        plain = str(int(amps))
        state = self.hass.states.get(entity_id) if entity_id else None
        options = (state.attributes.get("options") if state is not None else None) or []
        best: tuple[float, str] | None = None
        for opt in options:
            digits = "".join(ch for ch in str(opt) if ch.isdigit() or ch == ".")
            try:
                value = float(digits)
            except ValueError:
                continue
            if value <= amps + 1e-9 and (best is None or value > best[0]):
                best = (value, str(opt))
        return best[1] if best is not None else plain

    def _refresh_due(self, now: float) -> bool:
        """(#1530) Is the same value due again (the keep-alive, #392)?

        A charger with a reconciler ASKS it: the reconciler decided this
        cycle and sends the write as the keep-alive (``refresh_decided``).
        Anything else — a current load with no reconciler, a start with the
        value the box holds — is judged by the same rule on this device's
        own clock."""
        if getattr(self, "refresh_decided", False) is True:
            return True
        from ..coordinator.charger_reconciler import refresh_due
        return refresh_due(self._last_write_at, now,
                           self.watchdog_refresh_interval_s)

    async def _set_current(self, current: float) -> float:
        """Set charging current via entity or service."""
        current = round(current, 0)
        self._settle_charger_service()

        # (#545, reopened 2026-08-08) Min is a floor, enforced at the ONE
        # emit seam: the start ladder offered 6/8/9 A below a configured
        # minimum of 10, the stability hold froze 8 A, and the Zoe's
        # onboard charger cut to 0 W against a command it physically
        # cannot use. Whatever the layers above compute — ladder, zones,
        # holds — a NONZERO command never reaches the wire below the
        # floor. Zero stays zero: it is the stop intent, not a current.
        if 0 < current < self.min_current:
            _LOGGER.debug(
                "%s: lifting below-floor command %.0f A to the configured "
                "minimum %.0f A (#545)", self.name, current, self.min_current,
            )
            current = float(round(self.min_current))

        # #392 heartbeat dedup: skip the write only when the value didn't
        # change AND we've written recently. Without the time guard, a long
        # steady-state period (always_max holding 16 A, solar plateau) would
        # silently starve KEBA's failsafe watchdog → device drops to fallback
        # current → SEM still thinks it commanded 16 A and never re-writes.
        # Forcing a same-value re-write at WRITE_HEARTBEAT_INTERVAL_S keeps
        # the device watchdog refreshed and re-converges state after any
        # silent device-side reset (replug, KEBA reboot, failsafe trip).
        now = time.monotonic()
        if (
            abs(current - self._current_setpoint) < 1.0
            and self.is_active
            and not self._refresh_due(now)
            # (#1015) the same amps on another phase count is a new command
            and not self._phase_shape_pending()
        ):
            return self._status.current_consumption_w

        # Entity-platform services have strict schemas — sending the
        # per-integration param name produced "extra keys not allowed"
        # on EVERY command (#462, RienduPre, for number.set_value).
        # Generalized to the whole misconfigured-but-recoverable shape
        # (#485 K1): input_number.set_value and select.select_option
        # configured as the charger service bounced identically.
        _svc = (self.charger_service or "").strip().lower()
        _entity_svc_domain = _svc.split(".", 1)[0] if "." in _svc else ""

        # #487: HA core validates number writes against the ENTITY's
        # min/max BEFORE anything reaches the charger. Wallbox exposes
        # min=6 (IEC 61851), so writing 0 A to stop is structurally
        # impossible — it raised out_of_range every idle cycle (167×
        # in RienduPre's log) and, since the actuation Repair landed,
        # would false-trip it. Likewise a configured max above the
        # entity's max (Links: 6-16 A) bounced every ramp-up command.
        # Bound the write to the entity's range; a 0 A stop intent
        # skips the write entirely — the actual stop is the adapter's
        # job (pause switch / stop_session), and the number entity
        # cannot express it.
        # (#976) Some integrations turn the current number into a charging
        # profile the charge point KEEPS: a 0 A limit written there outlives
        # the session and ends every later start a second after it is
        # accepted — a lockout, not a pause (a charge point was left that way
        # on 18.09). The builder marks such entities; the stop is the
        # start/stop switch, and a 0 A write never leaves here.
        if current <= 0 and self._phases_by_current():
            # (#1015) not a write at all: the charger's own stop ends it
            return self._status.current_consumption_w
        if current <= 0 and self._zero_amps_would_lock():
            if not getattr(self, "_zero_refused_logged", False):
                self._zero_refused_logged = True
                _LOGGER.warning(
                    "%s: refusing to write 0 A to %s — on this integration a "
                    "0 A limit is a persisted charging profile that locks the "
                    "charge point, not a pause. The stop is the start/stop "
                    "switch (ev_start_stop_entity); set it if SEM has not "
                    "adopted it (#976).", self.name, self.current_entity_id)
            return self._status.current_consumption_w
        _entity_target = None
        if _entity_svc_domain in ("number", "input_number"):
            _entity_target = self.current_entity_id or self.charger_service_entity_id
        elif not self.charger_service and self.current_entity_id:
            _entity_target = self.current_entity_id
        skip_entity_write = False
        if _entity_target:
            bounded, skip_entity_write = self._bound_to_entity_range(
                _entity_target, current,
            )
            if not skip_entity_write and bounded != current:
                _LOGGER.debug(
                    "%s: clamping commanded %.0f A into %s's range → %.0f A",
                    self.name, current, _entity_target, bounded,
                )
                current = bounded

        try:
            if skip_entity_write:
                # Stop intent on a number entity that can't express 0 A.
                _LOGGER.debug(
                    "%s: 0 A stop not writable to %s (entity min > 0) — "
                    "relying on the adapter stop path (pause switch / "
                    "stop_session) (#487)",
                    self.name, _entity_target,
                )
            elif _entity_svc_domain in ("number", "input_number"):
                # Map it to the entity write it was meant to be.
                target = self.current_entity_id or self.charger_service_entity_id
                await self.send(_entity_svc_domain, "set_value", {"entity_id": target, "value": current})
            elif _entity_svc_domain == "select":
                # Amps exposed as a select: options are amp strings.
                target = self.current_entity_id or self.charger_service_entity_id
                await self.send("select", "select_option",
                                {"entity_id": target, "option": self._select_amp_option(cast(str, target), current)})
            elif self._phase_command(current) is not None:
                # (#1015) one current per phase: the phase choice and the
                # amps are ONE write. Never for a stop — see _phase_command.
                await self._send_phase_shape(current)
            elif self.charger_service:
                # Service-based control — param name varies per integration (#82)
                domain, service = self.charger_service.split(".", 1)
                service_data = {**(self.service_extra_data or {}),
                                self.service_param_name: current}
                # Some integrations need device_id (Easee, Zaptec)
                if self.service_device_id:
                    service_data["device_id"] = self.service_device_id
                # Pass entity_id only if service requires it (non-global services)
                elif self.charger_service_entity_id and not self.global_services:
                    service_data["entity_id"] = self.charger_service_entity_id
                # (#1015) the charger's own limit is no longer known to stand
                # at the maximum
                self._own_limit_lifted = False
                await self.send(domain, service, service_data)
            elif self.current_entity_id:
                # Number entity control
                await self.send("number", "set_value", {"entity_id": self.current_entity_id, "value": current})
            elif getattr(self, "_site_service_refused", False) and not (
                    self.start_stop_entity or self.start_service
                    or self.stop_service or getattr(self, "charge_mode_entity", None)):
                # (#1376) its only control was a whole site's limit, taken
                # off after the build: nothing here can act. Said as a
                # failed write (the Repair at three), never claimed as set —
                # the builder's gate skips such a charger when it can tell.
                raise RuntimeError(
                    "its saved current service sets a whole site's limit, which "
                    "SEM does not write, and it has no current control of its "
                    "own (#1376)")

            self._clear_actuation_failure()

            # (#855) A WITHHELD send is not a write. Observer mode runs this
            # whole path so the seam can record what it would have sent, but
            # nothing left the process — so SEM must not claim a setpoint or
            # refresh the write heartbeat. ``commanded_current`` is derived
            # from ``_current_setpoint`` and the coordinator deliberately
            # zeroes it while observing: in #536 a bridge automation on the
            # test rig drove the REAL charger off a stale setpoint, which is
            # exactly what publishing the WOULD value here would restore.
            if not getattr(self, "observer_mode", False):
                self._current_setpoint = current
                self._last_write_at = now  # #392: heartbeat tracker
            self._record_power_change()
            consumed = self.current_to_watts(current) if current >= self.min_current else 0.0
            self._status.current_consumption_w = consumed
            self._status.allocated_power_w = consumed
            if current >= self.min_current:
                if not self.is_active:
                    self._status.activation_count += 1
                    self._status.last_activated = datetime.now()
                self._status.state = DeviceState.ACTIVE
            else:
                self._status.state = DeviceState.IDLE
                self._status.last_deactivated = datetime.now()
            self._last_deactivated = self._status.last_deactivated  # (#644) unified clock
            return consumed

        except Exception as e:
            _LOGGER.error("Failed to set current on %s: %s", self.name, e)
            self._status.state = DeviceState.ERROR
            self._status.error_message = str(e)
            self._record_actuation_failure(e)
            return self._status.current_consumption_w

    def _record_actuation_failure(self, error: Exception) -> None:
        """Track consecutive set-current failures; raise a Repair at 3.

        RienduPre's #462 install failed EVERY current command for days
        with the evidence buried in per-cycle ERROR log lines — the user
        saw "SEM doesn't react" with no actionable surface. Three
        consecutive failures now raise a user-visible Repair naming the
        device and the error; it clears on the next successful write.
        """
        self._actuation_failures += 1
        if self._actuation_failures < 3 or self._actuation_repair_raised:
            return
        self._actuation_repair_raised = True
        try:
            from ..coordinator import repair_issues as _ri
            _ri.raise_charger_actuation_failed(
                self.hass, self.device_id,
                name=self.name, error=str(error),
            )
        except Exception as exc:  # noqa: BLE001 — never fail the cycle over a repair
            _LOGGER.debug("actuation-failure repair raise failed: %s", exc)

    def _clear_actuation_failure(self) -> None:
        """Reset the failure streak; clear the Repair after a good write.

        (#945) Deliberately does NOT touch the enable-block hold. A write to
        the CURRENT entity says nothing about the ENABLE switch — different
        entities — and ``stop_session`` ends in a 0 A write on every charger
        without a discrete stop mechanism, so zeroing the hold here let a
        charger drawing against SEM's IDLE reset it once per 60 s reassert
        dwell, and the 300 s window then never elapsed at all.
        The hold is retired by the reconciler, on a cycle that did not report
        the enable surface blocked.
        """
        if self._actuation_failures == 0 and not self._actuation_repair_raised:
            # #485 H5: the Repair is persistent (survives restart) but
            # these flags are instance state. After the reload that
            # fixing the config causes, the new instance's successful
            # writes hit this early-return and the stale ERROR Repair
            # stayed in the UI forever. Delete it once per instance —
            # async_delete_issue is a no-op when no issue exists.
            if not self._stale_repair_checked:
                self._stale_repair_checked = True
                try:
                    from ..coordinator import repair_issues as _ri
                    _ri.clear_charger_actuation_failed(self.hass, self.device_id)
                except Exception as exc:  # noqa: BLE001
                    _LOGGER.debug("stale actuation-repair clear failed: %s", exc)
            return
        self._actuation_failures = 0
        if self._enable_blocked_repair_raised:
            # (#945) This Repair belongs to the ENABLE surface, and a current
            # write is no evidence about that switch. Retiring it here deleted
            # the notice once per write while the already-elapsed hold stayed
            # armed, so the next blocked cycle re-raised it with no fresh
            # wait — a persistent ERROR Repair churning per write. The
            # condition ending retires it, in ``_note_enable_unblocked``.
            return
        if not self._actuation_repair_raised:
            return
        self._actuation_repair_raised = False
        try:
            from ..coordinator import repair_issues as _ri
            _ri.clear_charger_actuation_failed(self.hass, self.device_id)
        except Exception as exc:  # noqa: BLE001
            _LOGGER.debug("actuation-failure repair clear failed: %s", exc)

    def _note_enable_blocked(self, now: Optional[float] = None,
                             error: Optional[str] = None) -> bool:
        """(#945) The enable switch is not doing what SEM asked this cycle —
        is that a Repair yet?

        ``error`` is the sentence the owner reads and names WHICH fault this
        is (``repair_issues.ENABLE_UNREADABLE`` /
        ``ENABLE_WILL_NOT_HOLD``); it defaults to the unreadable one.

        An unreadable enable switch is the ABSENCE of evidence, not a
        rejected command: ``hass.states.get`` returns None for every entity
        whose integration has not finished loading, so an HA restart is
        indistinguishable from a renamed or app-locked switch. The old
        surface fed this straight into ``_record_actuation_failure``, whose
        threshold is three CYCLES — 30 seconds at the default interval — so
        SEM filed a persistent ERROR Repair half a minute into every
        restart, telling the owner that "the last 3+ current commands were
        rejected" when no command had been sent at all (#945, alexmc1510).

        The hold is the one #611 settled for exactly this question and that
        #824 already applies to this very entity: ``UNAVAILABLE_REPAIR_
        THRESHOLD_S`` of WALL CLOCK, so a warm-up cannot cry wolf however
        fast the coordinator cycles. Returns True once the Repair stands.
        """
        if not self._note_enable_unasserted(now):
            return False
        try:
            from ..coordinator import repair_issues as _ri
            detail = str(error or _ri.ENABLE_UNREADABLE)
            # A Repair the WRITE side raised owns the surface: three
            # rejected commands are harder evidence than a silent switch,
            # and both would be the same issue id.
            if self._actuation_repair_raised and not self._enable_blocked_repair_raised:
                return True
            if (self._enable_blocked_repair_raised
                    and self._enable_blocked_error == detail):
                return True
            # Either the first file of this episode, or the SAME episode
            # whose fault has changed under it: an entity that was absent
            # for the warm-up, came back, and then refused to hold is no
            # longer "unavailable/locked", and the owner must not be left
            # reading the first diagnosis forever. Same issue id, so the
            # re-file replaces the notice rather than adding one.
            self._enable_blocked_repair_raised = True
            self._actuation_repair_raised = True
            self._enable_blocked_error = detail
            _ri.raise_charger_actuation_failed(
                self.hass, self.device_id, name=self.name, error=detail,
            )
            return True
        except Exception as exc:  # noqa: BLE001 — never fail the cycle over a repair
            _LOGGER.debug("enable-blocked repair raise failed: %s", exc)
            return False

    def _note_enable_unasserted(self, now: Optional[float] = None) -> bool:
        """(#945 round 2) SEM wants the enable surface ON and it is not —
        open or advance the EPISODE clock, and answer "has this outlasted a
        restart's warm-up yet?". Never raises a Repair: the cycles in which
        SEM is still re-asserting the switch are part of the episode, not a
        verdict about it.

        The episode, not the sub-case, is what the clock is about. Round one
        put the wall clock on the UNREADABLE switch only and left the
        readable-but-``off`` one on ``_record_actuation_failure``'s three
        CYCLES — so the hold covered the half of a restart in which the
        entity does not exist yet, and the half after it appears (still
        ``off``, because the integration has not reached the box) reached a
        persistent ERROR Repair 80 s later. alexmc1510 restarted onto
        2.1.0-beta.22 and got the same notice with the other sentence in it.
        One episode — "SEM is asserting this switch and it is not holding" —
        one clock, retired by the reconciler on a cycle that neither
        re-asserts nor reports (``_note_enable_unblocked``).
        """
        if now is None:
            now = time.monotonic()
        if getattr(self, "observer_mode", False):
            # (#945 round 2) Observer mode runs the whole decision and brand
            # path and withholds only the SEND (#855). Not one ``turn_on``
            # left the process, so there is nothing here that could have
            # been refused — and this Repair tells the owner their hardware
            # is out of SEM's control. These cycles DRAIN rather than merely
            # not filling: an episode that was open when the switch was
            # flipped would otherwise sit frozen at whatever level it had
            # reached and file on the first cycle after observer mode ends,
            # with no warm-up at all.
            self._drain_enable_episode(now)
            return False
        hold = self._enable_hold_s()
        if hold is None:
            return False
        delta = self._enable_tick(now)
        if self._enable_blocked_since is None:
            self._enable_blocked_since = now
        # Capped at the hold: guilt is bounded, so RECOVERY is bounded too.
        # An uncapped bucket after a day of a dead switch would need a day of
        # good operation to pay off, and the notice would outlive the repair.
        self._enable_blocked_for = min(hold, self._enable_blocked_for + delta)
        return self._enable_blocked_for >= hold

    def _enable_hold_s(self) -> Optional[float]:
        """#611's warm-up, the one constant (class 46) — or None if the
        repair module cannot be read, in which case nothing is decided."""
        try:
            from ..coordinator import repair_issues as _ri
            return float(_ri.UNAVAILABLE_REPAIR_THRESHOLD_S)
        except Exception as exc:  # noqa: BLE001 — never fail a cycle over a repair
            _LOGGER.debug("enable-block hold unreadable: %s", exc)
            return None

    def _enable_tick(self, now: float) -> float:
        """Wall seconds since the last enable observation. Never negative and
        never the whole clock: the first observation of a lifetime has no
        predecessor to measure from, so it buys nothing."""
        last = self._enable_last_at
        self._enable_last_at = now
        if last is None or now <= last:
            return 0.0
        return now - last

    def _drain_enable_episode(self, now: float) -> None:
        """Good time pays the bucket down one-for-one; empty ends the
        episode and retires a Repair this path raised."""
        hold = self._enable_hold_s()
        if hold is None:
            return
        delta = self._enable_tick(now)
        self._enable_blocked_for = max(0.0, self._enable_blocked_for - delta)
        if self._enable_blocked_for > 0.0:
            return
        self._enable_blocked_since = None
        self._enable_blocked_error = None
        if not self._enable_blocked_repair_raised:
            return
        self._enable_blocked_repair_raised = False
        self._actuation_repair_raised = False
        try:
            from ..coordinator import repair_issues as _ri
            _ri.clear_charger_actuation_failed(self.hass, self.device_id)
        except Exception as exc:  # noqa: BLE001
            _LOGGER.debug("enable-blocked repair clear failed: %s", exc)

    def _note_enable_unblocked(self, now: Optional[float] = None) -> None:
        """(#945) This cycle asked nothing of the enable surface — start or
        advance the GOOD run, and once it has lasted as long as a fault would
        have had to, retire the episode and a Repair this path raised.

        Deliberately NOT ``_clear_actuation_failure``: that would also delete
        a genuine #462 Repair raised by three REJECTED writes, a different
        fact about the same charger sharing one issue id.

        (class 84) And deliberately NOT a first-of-lifetime clear either. The
        id is shared with the write side, and "the enable switch is not
        blocked" is no evidence that current commands land — on a service- or
        button-controlled charger there is no switch to be fine, so a
        first-cycle clear there would delete a genuine "every command
        rejected" Repair on the evidence of a switch that does not exist. A
        Repair a PREVIOUS lifetime left on this id is retired by #485 H5's
        first-good-write clear (``_stale_repair_checked``), which is evidence
        that SEM can command this charger.

        (round 2) And deliberately not an IMMEDIATE clear. A single good
        cycle is not the end of the episode — it is what an oscillating
        switch looks like between drops, and the #536 Eco-Smart/Autostart
        fault this whole surface exists for IS an oscillation: the box lets
        the relay go, SEM re-asserts, it reads ``on`` for one cycle, it is
        off again. Retiring on that blip reset the fault clock forever (the
        box became unreportable — strictly worse than crying wolf) and
        churned any standing notice, raising and deleting it once per blip.
        So good time pays the bucket down one second per second instead:
        forgiveness costs exactly what accusation cost, a blip buys back only
        a blip, and a charger the owner has actually fixed clears in the time
        its fault had earned. A Repair a previous LIFETIME left behind is
        still retired at once by #485 H5's first-good-write clear, which is
        real evidence and needs no hold.
        """
        if now is None:
            now = time.monotonic()
        self._drain_enable_episode(now)

    def _session_energy_sensor_id(self) -> Any | None:
        """Entity id of the box's OWN session-energy register sensor
        (KEBA: ``sensor.*_session_energy``) — same discovery strategy and
        the same no-negative-caching rule as ``_energy_target_sensor_id``."""
        cached = getattr(self, "_session_energy_sensor_cache", None)
        if cached:
            return cached
        found = None
        try:
            anchor = self.power_entity_id or self.current_sensor_entity_id
            if anchor and self.hass is not None:
                from homeassistant.helpers import entity_registry as er
                reg = er.async_get(self.hass)
                ent = reg.async_get(anchor)
                if ent is not None and ent.device_id:
                    for other in er.async_entries_for_device(reg, ent.device_id):
                        if other.entity_id.endswith("_session_energy"):
                            found = other.entity_id
                            break
                if not found:
                    obj = anchor.split(".", 1)[-1]
                    for suf in ("_charging_power", "_power", "_max_current"):
                        if obj.endswith(suf):
                            cand = ("sensor." + obj[: -len(suf)]
                                    + "_session_energy")
                            if self.hass.states.get(cand) is not None:
                                found = cand
                            break
                if not found:
                    prefix = anchor.split(".", 1)[-1].split("_", 1)[0]
                    cands = [
                        eid for eid in
                        self.hass.states.async_entity_ids("sensor")
                        if eid.endswith("_session_energy")
                        and eid.split(".", 1)[-1].startswith(prefix)
                    ]
                    if len(cands) == 1:
                        found = cands[0]
        except Exception:  # noqa: BLE001 — discovery never breaks a stop
            found = None
        if found:
            self._session_energy_sensor_cache = found
        return found

    def _standing_quota_kwh(self, session_kwh: float | None) -> float | None:
        """(#829) The box's UNMET energy quota from a previous stop, or None.

        None means "no standing quota — write one": no target register to
        read, a cleared register (0), a quota at/below the session (met or
        stale), or an unreadable state. Only a target strictly above the
        current session counts — that is a stop the box is still honouring.
        """
        if session_kwh is None:
            return None
        sensor = self._energy_target_sensor_id()
        if not sensor or self.hass is None:
            return None
        st = self.hass.states.get(sensor)
        try:
            target = finite_float(st.state)  # type: ignore[union-attr]  # a None raises and is caught below
        except (AttributeError, TypeError, ValueError):
            return None
        if target > 0 and target > float(session_kwh):
            return target
        return None

    def _box_session_kwh(self) -> float | None:
        """The box's session counter in kWh, or None. The quota math
        needs the BOX's number (it persists across enable/disable —
        live-verified), not SEM's own session bookkeeping."""
        sensor = self._session_energy_sensor_id()
        if not sensor or self.hass is None:
            return None
        st = self.hass.states.get(sensor)
        try:
            return finite_float(st.state)  # type: ignore[union-attr]  # a None raises and is caught below
        except (AttributeError, TypeError, ValueError):
            return None

    async def arm_failsafe(self) -> None:
        """Arm a NON-TRIPPING managed failsafe (#546 — managed-neutralize).

        Background: SEM's old failsafe (30 s, persist=0) left the box reverting
        to its built-in 6 A floor mid-charge → the 6↔9 A flap (PROD
        2026-06-24). evcc avoids this by DISABLING the KEBA failsafe — but live
        testing on a real P30 showed the failsafe can't be disabled over UDP
        (``timeout=0`` is accepted but the box keeps it on; likely a safety
        design — you can't switch off the watchdog that guards UDP control). So
        SEM NEUTRALISES it instead: a **long** timeout (``FAILSAFE_TIMEOUT_S``,
        600 s) the per-cycle current writes keep feeding, **persisted** so it
        OVERWRITES the box's short built-in failsafe, with the fallback at the
        charging FLOOR (not 6 A). It can't trip during normal charging, and a
        genuine 10-min controller-death lands the car on the floor, not 6 A.

        ``arm_failsafe_enabled`` (config ``keba_arm_failsafe``, default True)
        can be set False for boxes that CAN disable the failsafe at the charger
        (evcc-style); then SEM doesn't touch it and a Repair guides the user to
        disable it. ``steady_failsafe`` (default on) controls persistence."""
        # (#1163) A start voids any dead-man's OFF still waiting or resending.
        self._deadman_gen = getattr(self, "_deadman_gen", 0) + 1
        if not bool(getattr(self, "arm_failsafe_enabled", True)):
            _LOGGER.debug(
                "%s: not arming the charger failsafe (arm-failsafe option "
                "off) — a Repair guides disabling the box's own failsafe",
                self.name,
            )
            return
        domain = (self.charger_service or "").split(".", 1)[0]
        if not domain or not self.hass.services.has_service(domain, "set_failsafe"):
            return
        try:
            fallback_a = max(6, int(round(self.min_current)))
            steady = bool(getattr(self, "steady_failsafe", True))
            persist = 1 if steady else 0
            await self.send(domain, "set_failsafe", {"failsafe_timeout": FAILSAFE_TIMEOUT_S,
                 "failsafe_fallback": fallback_a, "failsafe_persist": persist})
            _LOGGER.info(
                "%s: charger failsafe set non-tripping via %s.set_failsafe "
                "(timeout=%ds, fallback=%dA, persist=%d)", self.name, domain,
                FAILSAFE_TIMEOUT_S, fallback_a, persist,
            )
        except Exception as e:  # noqa: BLE001
            _LOGGER.warning("Failed to set charger failsafe: %s", e)

    async def arm_failsafe_off(self, attempt: int = 1) -> None:
        """(#740) Re-arm the failsafe as a dead-man's OFF after a stop.

        The charging arm (``arm_failsafe``) points the fallback at the
        charging floor so a dead controller mid-charge lands the car on
        the floor. That same persisted floor is what fed an Off-mode car
        in ~3 kW bites through a SEM restart (PROD 2026-08-08, #740):
        masterless, the watchdog re-authorised a CHARGING current. After
        a SEM-initiated stop the correct dead-man state is OFF —
        fallback 0 A, short timeout, persisted — so the box itself
        enforces "off means off" across restarts, UDP loss, and firmware
        auto-start retries, until the next start sequence re-arms the
        charging failsafe. Same opt-out as the charging arm.
        """
        if not bool(getattr(self, "arm_failsafe_enabled", True)):
            return
        # (#1079) Another party steers this charger and SEM yields: a
        # persisted 0 A dead-man would end THEIR session ~10 s into any
        # masterless window (restart, unload; #1163). Nothing is armed.
        if getattr(self, "external_yield", False) is True:
            return
        domain = (self.charger_service or "").split(".", 1)[0]
        if not domain or not self.hass.services.has_service(domain, "set_failsafe"):
            return
        self._deadman_gen = getattr(self, "_deadman_gen", 0) + 1
        gen = self._deadman_gen
        try:
            await asyncio.sleep(DEADMAN_SETTLE_S)
            if gen != self._deadman_gen:
                return      # a start or a newer stop came in while we waited
            sent = await self.send(domain, "set_failsafe", {"failsafe_timeout": FAILSAFE_OFF_TIMEOUT_S,
                 "failsafe_fallback": 0, "failsafe_persist": 1})
            # (#1009) "Asked", not "re-armed". A brand integration may floor
            # the fallback at 6 A: the 0 A is then refused with no error, the
            # box keeps the charging failsafe SEM armed at start (600 s /
            # floor), and re-enables itself ~10 min after every stop (PROD
            # 26.09.2026). The read-back says what the box actually did; a
            # withheld (observer) write reads nothing back — the rigs share
            # the real box and must not judge PROD's write.
            _LOGGER.info(
                "%s: asked the box for a dead-man's OFF (failsafe timeout=%ds, "
                "fallback 0 A, persisted); read-back in %ds says whether it "
                "took (#740, #1009, try %d of %d)", self.name, FAILSAFE_OFF_TIMEOUT_S,
                FAILSAFE_READBACK_DELAY_S, attempt, DEADMAN_MAX_TRIES,
            )
            if sent:
                self._schedule_failsafe_readback(gen, attempt)
        except Exception as e:  # noqa: BLE001
            _LOGGER.warning(
                "Failed to arm the dead-man's-off failsafe: %s", e)

    def _schedule_failsafe_readback(self, gen: int = 0, attempt: int = 1) -> None:
        """(#1009) One delayed look at the box's failsafe, after asking."""
        try:
            from homeassistant.helpers.event import async_call_later
            async_call_later(self.hass, FAILSAFE_READBACK_DELAY_S,
                             partial(self._failsafe_readback, gen=gen,
                                     attempt=attempt))
        except Exception as e:  # noqa: BLE001
            _LOGGER.debug("%s: failsafe read-back not scheduled: %s",
                          self.name, e)

    def _failsafe_readback_state(self) -> State | None:
        """The box's failsafe entity, or None when there is nothing to read.

        Brand-blind: any binary_sensor carrying ``fallback_current`` and
        ``failsafe_timeout`` attributes whose id shares this charger's brand
        token (``_brand_key``). None is "could not ask", never "the box
        agreed" (#925).
        """
        brand = self._brand_key()
        if not brand:
            return None     # no token to match on: any sensor could be another charger's
        try:
            states = self.hass.states.async_all("binary_sensor")
        except Exception:  # noqa: BLE001
            return None
        for st in states or []:
            attrs = getattr(st, "attributes", None) or {}
            if "fallback_current" not in attrs or "failsafe_timeout" not in attrs:
                continue
            if brand and brand not in str(getattr(st, "entity_id", "")):
                continue
            return st
        return None

    @callback
    def _failsafe_readback(self, _now: datetime | None = None, *, gen: int = 0,
                           attempt: int = DEADMAN_MAX_TRIES) -> None:
        """(#1009) Say what the box did with the dead-man's OFF, once."""
        if gen and gen != getattr(self, "_deadman_gen", 0):
            return      # SEM has armed the box again since: this ask is stale
        st = self._failsafe_readback_state()
        if st is None:
            _LOGGER.debug("%s: no failsafe read-back entity — the dead-man's "
                          "OFF cannot be verified", self.name)
            return
        attrs = getattr(st, "attributes", None) or {}
        try:
            fallback = float(attrs.get("fallback_current") or 0)
            timeout = float(attrs.get("failsafe_timeout") or 0)
        except (TypeError, ValueError):
            return
        if fallback <= 0:
            self._deadman_refused_logged = False   # fixed: a relapse is worth saying again
            _LOGGER.info("%s: dead-man's OFF confirmed on read-back (%s: "
                         "%.0f s / 0 A)", self.name, st.entity_id, timeout)
            return
        # (#1163) A dropped command, not a refusal, until it fails every
        # try. Only while the car is still stopped: a resend during a
        # session would point a charging box at 0 A.
        if attempt < DEADMAN_MAX_TRIES and not getattr(self, "_session_active", False):
            _LOGGER.info("%s: the box still shows %.0f s / %.0f A — asking "
                         "again (try %d of %d)", self.name, timeout, fallback,
                         attempt + 1, DEADMAN_MAX_TRIES)
            self.hass.async_create_task(self.arm_failsafe_off(attempt + 1))
            return
        if getattr(self, "_deadman_refused_logged", False):
            return
        self._deadman_refused_logged = True
        _LOGGER.warning(
            "%s: the box kept its failsafe at %.0f s / %.0f A (%s) — it "
            "refuses a 0 A fallback, so Off and Pause are best-effort here: "
            "it will resume by itself about %.0f s after a stop. The Repair "
            "SEM raises for this charger says what to change (#1009)",
            self.name, timeout, fallback, st.entity_id, timeout,
        )

    def _energy_target_sensor_id(self) -> Optional[str]:
        """Entity id of the box's OWN energy-target register sensor, if the
        charger integration exposes one (KEBA: ``sensor.*_energy_target``).

        Discovered once via the entity registry as a sibling of the configured
        power sensor's device — same strategy as the SOC / temperature sibling
        discovery. None when undiscoverable (non-KEBA, no registry entry)."""
        cached = getattr(self, "_energy_target_sensor_cache", None)
        if cached:
            return cast("Optional[str]", cached)
        # NO negative caching (PROD 2026-07-18): the first lookup can run
        # before the entity registry is ready at boot — caching that None
        # permanently killed the guard backstop for the process lifetime
        # (the armed flag is instance state and resets on reload, so the
        # sensor check was the ONLY durable detector — and it was dark).
        # Retry every call until found; cache only a positive hit.
        found = None
        try:
            anchor = self.power_entity_id or self.current_sensor_entity_id
            if anchor and self.hass is not None:
                # Strategy 1 — device-registry sibling (integrations that
                # attach entities to a device).
                from homeassistant.helpers import entity_registry as er
                reg = er.async_get(self.hass)
                ent = reg.async_get(anchor)
                if ent is not None and ent.device_id:
                    for other in er.async_entries_for_device(reg, ent.device_id):
                        if other.entity_id.endswith("energy_target"):
                            found = other.entity_id
                            break
                # Strategy 2 — name derivation. The KEBA integration is a
                # hub-style YAML platform whose entities carry NO device_id
                # (PROD 2026-07-18: device-registry discovery structurally
                # blind → the guard backstop never fired). Derive the
                # register sensor from the anchor's naming:
                # sensor.<box>_charging_power → sensor.<box>_energy_target.
                if not found:
                    obj = anchor.split(".", 1)[-1]
                    for suf in ("_charging_power", "_power", "_max_current"):
                        if obj.endswith(suf):
                            cand = "sensor." + obj[: -len(suf)] + "_energy_target"
                            if self.hass.states.get(cand) is not None:
                                found = cand
                            break
                # Strategy 3 — unique prefix match across all states.
                if not found:
                    prefix = anchor.split(".", 1)[-1].split("_", 1)[0]
                    cands = [
                        eid for eid in self.hass.states.async_entity_ids("sensor")
                        if eid.endswith("_energy_target")
                        and eid.split(".", 1)[-1].startswith(prefix)
                    ]
                    if len(cands) == 1:
                        found = cands[0]
        except Exception:  # noqa: BLE001 — discovery must never break a command
            found = None
        if found:
            self._energy_target_sensor_cache = found
        elif not getattr(self, "_energy_target_warned", False):
            self._energy_target_warned = True
            _LOGGER.debug(
                "%s: energy-target register sensor not discoverable (yet) — "
                "the guard backstop retries each charge command", self.name,
            )
        return found

    async def ensure_energy_guard_released(self) -> None:
        """(#553 follow-up) Verify the box actually RELEASED the runaway-cap
        energy target — and re-send the release if not.

        ``start_session`` sends ``set_energy 0`` exactly once, fire-and-forget.
        KEBA speaks lossy UDP: PROD 2026-07-17 showed the release datagram
        dropped — the box kept its armed 1 kWh target, terminated every new
        session within seconds (session_energy 9.1 ≥ target 1.0), and the car
        burst-cycled for 25 minutes while SEM faithfully wrote currents into a
        session the box kept killing. SEM reconciles the *current* every
        cycle; the guard register must be reconciled the same way, not
        trusted from one write.

        Checks SEM's own armed flag AND (when discoverable) the box's
        ``energy_target`` sensor; either says armed → re-send ``set_energy 0``.
        Cheap no-op in the common case (flag False + sensor 0/absent).
        """
        armed = bool(getattr(self, "_idle_guard_armed", False))
        if not armed:
            sensor = self._energy_target_sensor_id()
            if sensor:
                st = self.hass.states.get(sensor) if self.hass else None
                if st is not None and st.state not in (
                    "unknown", "unavailable", None, "",
                ):
                    try:
                        armed = finite_float(st.state) > 0
                    except (ValueError, TypeError):
                        armed = False
        if not armed:
            return
        domain = (self.charger_service or "").split(".", 1)[0]
        if not (domain and self.hass.services.has_service(domain, "set_energy")):
            return
        try:
            await self.send(domain, "set_energy", {"energy": 0})
            self._idle_guard_armed = False
            _LOGGER.info(
                "%s: released a STALE energy-target guard the box still held "
                "(lost/unapplied set_energy release, #553) — charging can "
                "proceed unbounded again", self.name,
            )
        except Exception as e:  # noqa: BLE001
            _LOGGER.warning(
                "%s: stale energy-target guard release failed (%s) — the box "
                "may keep ending sessions at the runaway cap", self.name, e,
            )

    async def start_session(self, energy_target_kwh: float = 0) -> None:
        """Start a charging session.

        Uses the charger profile to determine the correct start method (#82):
        - KEBA: service enable + optional failsafe/energy target
        - Easee: action_command service with "resume"
        - Wallbox/Heidelberg: switch entity turn_on
        - Zaptec/ChargePoint: button entity press
        - go-eCharger/OpenWB: select entity set mode
        - Fallback: probe for domain.enable service (KEBA pattern)
        """
        try:
            # 1. Profile-based start (preferred). (#940) The branch is
            # NAMED by ``session_start_mechanism`` rather than re-derived
            # here, so ``ensure_enabled`` asks the same question this
            # answers and the two cannot drift apart.
            mechanism = self.session_start_mechanism()
            if mechanism == SESSION_START_SERVICE:
                domain, service = self.start_service.split(".", 1)  # type: ignore[union-attr]  # a None raises and is caught below
                data = dict(self.start_service_data or {})
                if self.service_device_id:
                    data["device_id"] = self.service_device_id
                await self.send(domain, service, data)
            elif mechanism == SESSION_START_CHARGE_MODE:
                await self.send("select", "select_option", {"entity_id": self.charge_mode_entity, "option": self.charge_mode_start})
            elif mechanism == SESSION_START_STOP_ENTITY:
                domain = self.start_stop_entity.split(".")[0]  # type: ignore[union-attr]  # a None raises and is caught below
                if self._start_switch_reads_running():
                    _LOGGER.debug(
                        "%s: %s already shows a running session, no "
                        "start sent (#976)", self.name, self.start_stop_entity)
                elif domain in ("switch", "input_boolean"):
                    # (#1042) turn_off for a switch named for the pause
                    await self.send(domain, switch_service(
                        self.hass, self.start_stop_entity, run=True),
                        {"entity_id": self.start_stop_entity})
                elif domain == "button":
                    await self.send("button", "press", {"entity_id": self.start_stop_entity})
            elif mechanism == SESSION_START_CHARGER_SERVICE:
                # 2. KEBA-style fallback: probe for enable/disable services
                domain = self.charger_service.split(".", 1)[0]  # type: ignore[union-attr]  # a None raises and is caught below

                # Failsafe: a no-op by default now (#546, evcc-style — SEM
                # doesn't arm the KEBA failsafe; a Repair guides disabling it at
                # the box). Only arms when opted in via ``keba_arm_failsafe``.
                await self.arm_failsafe()

                # Set energy target if supported (KEBA). #553: when SEM has
                # no target, EXPLICITLY clear the register (0 = no limit) —
                # stop_session() arms a ~1 Wh idle-guard there so a firmware
                # auto-start (#315) self-terminates at the box; every real
                # SEM start must release that guard or the session would end
                # at 1 Wh. SEM owns the KEBA session-energy register.
                if self.hass.services.has_service(domain, "set_energy"):
                    await self.send(domain, "set_energy", {"energy": energy_target_kwh if energy_target_kwh > 0 else 0})
                    self._idle_guard_armed = False

                # Pilot cycle: disable/enable for cars that need fresh signal
                if self.needs_pilot_cycle and self.hass.services.has_service(domain, "disable"):
                    await self.send(domain, "disable", {})
                    await asyncio.sleep(3)

                # Enable charger. The historically-working sequence
                # (v1.5.0–v1.6.x) is: set_failsafe → set_energy →
                # (optional pilot cycle) → enable. ``keba.authorize`` is
                # NOT in this sequence — it's an RFID-flow primitive for
                # installs that require per-session card auth, and adding
                # it speculatively risks toggling KEBA into an
                # auth-rejected state. The auth-rejected behaviour we
                # observed on PROD 2026-06-02 15:08 UTC is mitigated
                # structurally by ``ChargerAdapter.attempt_idle()`` (the
                # IDLE-debounce — see ``actuate.py``), which prevents
                # ``keba.disable`` from firing on transient solar dips.
                if self.hass.services.has_service(domain, "enable"):
                    await self.send(domain, "enable", {})

            self._session_active = True
            await self._remember_parked(False)   # (#935) SEM said yes again
            _LOGGER.info("Charging session started for %s", self.name)
        except Exception as e:
            _LOGGER.error("Failed to start session on %s: %s", self.name, e)

    async def park_off(self) -> None:
        """(park-on-disconnect) Leave the box actively OFF for the NEXT car.

        Distinct from ``stop_session``: there is no live session to bound
        (the car is gone), and the quota-hold ``stop_session`` writes would
        be inherited by the next plug-in as a fresh 1 kWh allowance — the
        auto-charge this exists to prevent. A gone car gets a plain disable
        (contactor open) plus the dead-man's-off failsafe, held until SEM
        next decides to charge (which re-enables via ``start_session``).
        The pre-SEM automation on PROD did exactly this — ``keba.disable`` after
        every charge — which is why a plug-in never auto-started there.
        """
        domain = (self.charger_service or "").split(".", 1)[0]
        _parked_it = False
        try:
            if domain and self.hass.services.has_service(domain, "disable"):
                # (#1027) The claim comes from the send, not from "it did not
                # raise": ``send`` returns False when the command was withheld
                # and the box therefore never heard it.
                _parked_it = bool(await self.send(domain, "disable", {}))
                if _parked_it:
                    _LOGGER.info(
                        "%s: parked OFF on disconnect via %s.disable — the box "
                        "holds the no until the next charge", self.name, domain)
            elif self.start_stop_entity:
                sdomain = self.start_stop_entity.split(".")[0]
                if sdomain in ("switch", "input_boolean"):
                    _parked_it = bool(await self.send(
                        sdomain, switch_service(
                            self.hass, self.start_stop_entity, run=False),
                        {"entity_id": self.start_stop_entity}))
        except Exception as e:  # noqa: BLE001 — surfaced, never fatal
            _LOGGER.error("park_off(%s): disable failed: %s", self.name, e)

        # (#935) SEM is the reason this box is saying no, so SEM owes it a
        # yes when SEM goes away. Recorded explicitly rather than inferred
        # from the intent enum: ``command_disable`` and ``command_park_off``
        # both end at DISABLE, and only one of them means "SEM parked it".
        #
        # (#935 review) And ONLY when a park actually landed. Set
        # unconditionally, a charger with no disable service and no
        # start/stop entity — the documented "stop is unenforceable" config —
        # took the flag without a single write, and the teardown would then
        # "hand back" a box SEM had never touched. That is the #908 rule
        # inverted, by the code that exists to honour it.
        if _parked_it:
            await self._remember_parked(True)

        # SEM is done with this session whether or not every write landed —
        # set the bookkeeping first so a best-effort failure below cannot
        # leave the session falsely "active" (a partial box in a unit test,
        # a dropped UDP packet in the field).
        self._session_active = False
        self._current_setpoint = 0.0
        self._status.state = DeviceState.IDLE
        self._status.current_consumption_w = 0.0
        self._last_write_at = 0.0

        # Best-effort: park the stored current low and arm the dead-man's OFF
        # so the box holds the no even across a SEM outage (#740). Neither is
        # load-bearing for "parked"; each fails independently.
        try:
            await self._set_current(0)
        except Exception as e:  # noqa: BLE001
            _LOGGER.debug("park_off(%s): current park skipped: %s", self.name, e)
        try:
            await self.arm_failsafe_off()
        except Exception as e:  # noqa: BLE001
            _LOGGER.debug("park_off(%s): dead-man arm skipped: %s", self.name, e)

    async def _remember_parked(self, parked: bool) -> None:
        """(#935 review) The park debt, written where it outlives this process.

        ``_sem_parked`` alone was an instance attribute rebuilt False on every
        setup, and the reconciler cannot re-derive it: ``PARK_OFF`` fires on
        the connect→disconnect EDGE, and a box that is already empty at boot
        is a steady state, not an edge (``charger_reconciler``: "an empty box
        at boot has nothing to park"). So park → restart → remove left the
        charger disabled with its persisted dead-man failsafe holding 0 A and
        nothing on the system that knew why — the precise sentence this whole
        issue opens with. Same hole #949 had just closed one layer over, for
        the inverter's charge limit.

        (#1027) THE ONE GATE for the whole debt. While SEM is only watching,
        ``send`` withholds every command and returns False — but both callers
        read "the call did not raise" as "the box was parked" and took the debt
        anyway. A rig watching a box another SEM controls wrote a park record
        on every disconnect, adopted it after a restart, and handed the charger
        back on removal — the first real command of its life, on hardware it
        had never touched. Watching takes no debt and pays none, in either
        direction: the record belongs to the lifetime that really parked the
        box, and is left exactly as it is.
        """
        if getattr(self, "observer_mode", False):
            _LOGGER.debug(
                "%s: watching only — no park debt recorded (wanted %s)",
                self.name, parked)
            return
        await self._write_park_record(parked)

    async def _write_park_record(self, parked: bool) -> None:
        """The record itself, with no gate in front of it.

        (#1027 review) Separate from ``_remember_parked`` for one caller:
        ``release_to_user`` has ALREADY decided, and it has awaited several
        sends since. If the switch is flipped during those awaits, a gate
        read a second time would keep the debt on a box that was just handed
        back — and the next setup would adopt a park already paid, the
        "#935, live on PROD 13.09" bug. One decision, one lifetime.
        """
        self._sem_parked = bool(parked)
        store = getattr(self, "_park_store", None)
        if store is None:
            return
        try:
            record = await store.async_load() or {}
            ids = set(record.get("parked") or [])
            key = str(getattr(self, "charger_id", "") or self.name)
            if parked:
                ids.add(key)
            else:
                ids.discard(key)
            await store.async_save({"parked": sorted(ids)})
        except Exception:  # noqa: BLE001 — a record never costs a command
            _LOGGER.debug("%s: could not record the park state", self.name,
                          exc_info=True)

    def adopt_park_state(self, parked_ids: Any) -> None:
        """Take over a park this install left behind in a previous lifetime.

        (#1027) Not while SEM is only watching. Taking over a park is taking
        on the duty to hand the box back, and a lifetime that commands nothing
        cannot owe that. The record stays where it is — the first lifetime that
        can command adopts it (see ``_push_observer_mode_to_devices``).
        """
        if getattr(self, "observer_mode", False):
            return
        key = str(getattr(self, "charger_id", "") or self.name)
        if key in set(parked_ids or ()):
            self._sem_parked = True

    async def release_to_user(self, *, reason: str = "removal") -> Optional[str]:
        """(#935) Hand the box back when SEM goes away for good.

        A parked box holds its "no" three ways: the contactor is disabled, the
        stored current is 0 A, and a PERSISTED dead-man failsafe re-asserts
        0 A every few minutes. Together that is exactly the point — the box
        keeps refusing while SEM is not there to say otherwise (#740). It is
        also why removing SEM leaves a charger that will not start and gives
        no reason: the standing no outlives the thing that meant it.

        So on removal and on disable, SEM undoes its own three:

        1. **enable** — the same four-way ``start_session`` uses: the profile's
           start service, a charge-mode select, a start/stop switch, or the
           charger domain's own ``enable``. Never the domain's *authorise*
           call: authorisation is the owner's, not ours, and SEM has never
           touched it.
        2. **failsafe** — re-armed at the CHARGING fallback rather than 0 A,
           so a box left alone lands on its floor instead of on a standing
           off. Skipped entirely when SEM never armed it (the arm-failsafe
           option off), because then there is nothing of SEM's to undo.
        3. **nothing else** — no current is written, no session is opened, no
           energy target is set. Handing a box back is not starting a charge.

        Gated on ``_sem_parked``: a box SEM never parked is left exactly as
        found. That is #908's rule, which #936 extended to batteries and #949
        to the inverter's charge limit; the charger is the last one.

        Returns a one-line description of what it did, or None when there was
        nothing to undo. Never raises — a teardown must always complete.
        """
        if not getattr(self, "_sem_parked", False):
            return None
        if getattr(self, "observer_mode", False):
            # (#1027) A watching SEM has parked nothing, so it has nothing to
            # hand back. #936 wrote this rule for batteries and #955 for the
            # export cut; the charger was the one that still said yes here.
            _LOGGER.info("#1027 %s: watching only — the box is left exactly "
                         "as it is on %s", self.name, reason)
            return None
        did: list[str] = []
        # (#935 review) BOUNDED. ``hass.services.async_call`` takes no timeout
        # and neither did anything here, so a charger integration whose
        # handler stalls — an ordinary failure for a cloud-backed one — hung
        # ``async_remove_entry``, which HA awaits while holding the entry's
        # setup lock. The removal would simply never finish. A hand-back is
        # best-effort by nature; nothing here is worth blocking a removal.
        async def _bounded(coro: Coroutine[Any, Any, bool] | Coroutine[Any, Any, None]) -> Any:
            # (#1362) the WAIT is bounded, not the write: a wait cut short
            # cancelled a slow cloud's hand-back, and the park record
            # below was still cleared as paid
            from ..utils.answered_call import async_await_answered
            return await async_await_answered(
                coro, _RELEASE_TIMEOUT_S, f"{self.name} hand-back")

        try:
            # (#940) The same ONE resolver ``start_session`` dispatches on —
            # this chain used to be a second hand-written copy of it, and a
            # brand added to one would have been missed by the other.
            mechanism = self.session_start_mechanism()
            if mechanism == SESSION_START_SERVICE:
                domain, service = self.start_service.split(".", 1)  # type: ignore[union-attr]  # a None raises and is caught below
                data = dict(self.start_service_data or {})
                if self.service_device_id:
                    data["device_id"] = self.service_device_id
                await _bounded(self.send(domain, service, data))
                did.append(cast(str, self.start_service))
            elif mechanism == SESSION_START_CHARGE_MODE:
                # (#1610) a force-state select goes back to its neutral code
                # (the box's own logic), not to the start option: that one
                # forces a charge on the next car, with SEM gone
                option = (hand_back_code(self.hass, self.charge_mode_entity)
                          or self.charge_mode_start)
                await _bounded(self.send("select", "select_option", {
                    "entity_id": self.charge_mode_entity,
                    "option": option}))
                did.append(f"{self.charge_mode_entity}="
                           f"{listed_option(self.hass, self.charge_mode_entity, option)}")
            elif mechanism == SESSION_START_STOP_ENTITY:
                domain = self.start_stop_entity.split(".")[0]  # type: ignore[union-attr]  # a None raises and is caught below
                if self._start_switch_reads_running():
                    pass    # (#976) already on: nothing to hand back
                elif domain in ("switch", "input_boolean"):
                    service = switch_service(
                        self.hass, self.start_stop_entity, run=True)
                    await _bounded(self.send(
                        domain, service,
                        {"entity_id": self.start_stop_entity}))
                    did.append(f"{self.start_stop_entity} {service}")
            elif mechanism == SESSION_START_CHARGER_SERVICE:
                domain = self.charger_service.split(".", 1)[0]  # type: ignore[union-attr]  # a None raises and is caught below
                if self.hass.services.has_service(domain, "enable"):
                    await _bounded(self.send(domain, "enable", {}))
                    did.append(f"{domain}.enable")
        except (Exception, asyncio.TimeoutError) as e:  # noqa: BLE001
            _LOGGER.warning("release_to_user(%s): enable failed: %s",
                            self.name, e)
        try:
            # Puts the charging fallback back over the dead-man OFF. Its own
            # opt-out check means this is a no-op on a box SEM never armed.
            await _bounded(self.arm_failsafe())
            did.append("failsafe → charging fallback")
        except (Exception, asyncio.TimeoutError) as e:  # noqa: BLE001
            _LOGGER.debug("release_to_user(%s): failsafe reset skipped: %s",
                          self.name, e)
        # (#935, live on PROD 13.09) Clear the RECORD, not just the flag. The
        # hand-back set `_sem_parked = False` and left
        # `sem.parked.<entry>` still naming this charger, so the next setup
        # adopted a park that had already been handed back — and the next
        # disable would "enable" a box SEM had not disabled. The debt is paid;
        # the record has to say so. (#1027) Written straight, without the
        # gate: the decision was made at the top of this method, and the
        # switch may have flipped during the awaits since.
        await self._write_park_record(False)
        if not did:
            return None
        said = f"{self.name}: handed back on {reason} — " + ", ".join(did)
        _LOGGER.info("#935 %s", said)
        return said

    async def stop_session(self) -> None:
        """Stop the charging session.

        Uses the charger profile to determine the correct stop method (#82).

        Logs which mechanism fired and warns if none did (which means we're
        relying on ``_set_current(0)`` alone to stop charging — that works
        on chargers where 0 A == pause, but NOT on KEBA where 0 A is
        documented as "minimum" and the contactor stays closed without an
        explicit ``keba.disable`` call (v1.6.3 PROD soak regression).
        """
        stop_method = None
        # (#1015) after any stop the next start restores the charger's limit
        self._own_limit_lifted = False
        try:
            if self.stop_service:
                domain, service = self.stop_service.split(".", 1)
                data = dict(self.stop_service_data or {})
                if self.service_device_id:
                    data["device_id"] = self.service_device_id
                await self.send(domain, service, data)
                stop_method = f"stop_service={self.stop_service}"
            elif cast("tuple[Any, ...]", self.stop_select()) is not None:
                _select, _option = cast("tuple[Any, ...]", self.stop_select())
                await self.send("select", "select_option", {"entity_id": _select, "option": _option})
                stop_method = f"charge_mode={_option}"
            elif self.start_stop_entity:
                domain = self.start_stop_entity.split(".")[0]
                if domain in ("switch", "input_boolean"):
                    # (#1042) turn_on for a switch named for the pause
                    service = switch_service(
                        self.hass, self.start_stop_entity, run=False)
                    await self.send(domain, service, {"entity_id": self.start_stop_entity})
                    stop_method = f"{domain}.{service}={self.start_stop_entity}"
                elif domain == "button":
                    # (#804 B4a) The old code GUESSED a stop button by
                    # string-rewriting the start entity's id (resume→stop,
                    # then _stop→_stop_charging) — pressing an entity nobody
                    # named, on the strength of a naming convention. Deleted.
                    # A button-surface charger (Zaptec resume, Wattpilot
                    # start) stops through the CURRENT path — command_idle
                    # writes 0, which both reporters' hardware honours as a
                    # soft pause — and the button exists to come BACK, via
                    # ensure_enabled. Pressing a guessed id is worse than
                    # pressing nothing.
                    # …and only when that write can actually land. On a box
                    # whose current number stops at 6 A the 0 A write is
                    # skipped (#487), so naming a stop method here recorded
                    # a park debt for a stop that never happened and hid the
                    # #627 repair. Say nothing fired, and the warning below
                    # plus ``can_stop_charging`` tell the truth.
                    if self._zero_write_can_stop():
                        stop_method = ("current-0 (button surface: stop rides "
                                       "the current write)")
            elif self.charger_service:
                # KEBA-style fallback
                domain = self.charger_service.split(".", 1)[0]
                # (#829, live PROD 21.08 evening) ONE stop, ONE quota. The
                # reconciler re-asserts a standing stop every 60 s while the
                # box still draws — right for a `disable`, self-defeating
                # here: each re-assert rewrote quota = session + margin, so
                # the finish line moved ahead of the car forever (log:
                # quota-hold 1.8 → 2.0 → 3.7 → 3.8 …). A car drawing under
                # 18 kW can never consume the 0.3 kWh margin inside one 60 s
                # dwell, so the "stop" charged unbounded — until the #763
                # ceasefire silenced the rewrites and the box promptly
                # reached the LAST quota and suspended natively, which is
                # this mechanism working the moment SEM stopped moving it.
                #
                # So: while the box still holds an UNMET quota of ours, the
                # stop is already in force — touch nothing and let the box
                # arrive. Rewrite only when the register reads cleared (lost
                # write / defiance — the re-assert's actual job) or the
                # quota is already met/stale. No target sensor → rewrite,
                # exactly today's behaviour: an unverifiable box gets the
                # safe default.
                # (#853/#854, rule 28.08) A STOP MUST NEVER ENABLE.
                #
                # The quota-hold did exactly that: set_current(min) +
                # set_energy(quota) + ENABLE, so the box would charge to a
                # satisfied target and suspend itself. On a box that is
                # already idle that sequence is not a stop — it is a START,
                # and it hands the car the firmware's 1 kWh floor (measured:
                # any non-zero target under 1 kWh is rounded up to 1.0) that
                # nobody asked for. That is what "Min = 0 still charges
                # 1 kWh" always was: SEM's own commands, not the charger.
                #
                # It also made SEM fight ITSELF. With the quota-hold on one
                # intent and a plain disable on the other, the box was
                # enabled and disabled in turn — logged as a "stop war the
                # charger keeps restarting itself", which the charger was
                # not doing. Measured on PROD the same evening: plugged in
                # and disabled, the box drew nothing for 28 minutes, and
                # every start in that window followed a SEM enable.
                #
                # A disable stops a DRAWING box in ~3 s (measured) and holds
                # while SEM is alive. The idle guard below still bounds a
                # rogue session while SEM is DOWN (#553) — and it writes a
                # target without ever enabling, which is the whole point.
                if self.hass.services.has_service(domain, "disable"):
                    # (#854) THE STOP IS ONE CALL. PROD's own automation, which
                    # has run this exact box for two years:
                    #
                    #     alias: Keba Disable
                    #     actions: [ {action: keba.disable} ]
                    #
                    # Everything SEM added here made it worse, all measured
                    # on PROD 28.08:
                    #
                    #  * the quota-hold ENABLED the box with a 1 kWh target so
                    #    it would charge into it and suspend. On an idle box
                    #    that is a START — the whole of "Min = 0 still charges
                    #    1 kWh", SEM's own command. (energy_target 0.0 → 1.0
                    #    at 20:00:39; power 0.12 → 3.2 kW at 20:00:56 — the
                    #    target moved BEFORE the box drew.)
                    #  * running that against a plain disable on the other
                    #    intent made SEM alternate enable/disable and report
                    #    it as "the charger keeps restarting itself against
                    #    SEM's stop". The charger was innocent.
                    #  * a session-derived quota walked ahead of the car on
                    #    every 60 s re-assert (#829's treadmill).
                    #  * the #553 "idle guard" is not small: the firmware
                    #    floors any non-zero target at 1.0 kWh (measured
                    #    0.3 → 1.0, 0.5 → 1.0), so the guard IS an allowance
                    #    waiting for the next enable to spend.
                    #
                    # A disable opens the contactor — measured 3 s to stop a
                    # drawing box. Nothing else is needed.
                    await self.send(domain, "disable", {})
                    stop_method = f"{domain}.disable"
                else:
                    _LOGGER.warning(
                        "stop_session(%s): charger_service=%s configured but "
                        "%s.disable service is not registered — falling back to "
                        "_set_current(0), which does NOT open a service-"
                        "controlled contactor. "
                        "Check that the underlying charger integration is loaded.",
                        self.name, self.charger_service, domain,
                    )

            # (#854) A KEBA disable IS the stop — send nothing after it.
            # PROD's own automation is one call and has run this hardware for
            # two years; every extra command SEM sent around it cost energy
            # or started a fight with itself. The 0 A write and the dead-man
            # arm stay for the other brands, where a current write IS the
            # stop mechanism.
            _stopped_by_disable = bool(
                stop_method and stop_method.endswith(".disable"))
            if not _stopped_by_disable:
                # Other brands stop BY the current write — keep it.
                await self._set_current(0)
            # (#740) The dead-man OFF stays on every path, including the
            # bare disable, because it is the COUNTERPART to the charging
            # failsafe ``start_session`` arms: without it a SEM restart
            # lands the car on that charging fallback (observed on PROD
            # 08.08 — an Off-mode car fed in ~3 kW bites through a
            # restart). It commands no charge and grants no energy; it is
            # the box's own standing "no" for the window where SEM is not
            # there to say it.
            await self.arm_failsafe_off()
            # (#935) Same standing "no" as park_off, so the same debt — and
            # only when a stop mechanism actually fired (``stop_method`` is
            # None when SEM relied on _set_current(0) alone and wrote no
            # standing refusal to undo).
            if stop_method is not None:
                await self._remember_parked(True)
            self._session_active = False
            self._status.state = DeviceState.IDLE
            self._status.current_consumption_w = 0.0
            self._current_setpoint = 0.0
            self._last_write_at = 0.0  # #392: reset heartbeat tracker on session stop

            if stop_method is None and not self._no_stop_warned:
                self._no_stop_warned = True
                # No brand-specific stop fired — relying on _set_current(0) alone.
                # That works on Wallbox / Easee / go-e / OpenEVSE (firmware treats
                # 0 A as pause) but NOT on KEBA (0 A is "minimum", contactor stays
                # closed; needs keba.disable). Warning so this case is visible in
                # PROD logs the next time the bug class re-emerges.
                _LOGGER.warning(
                    "stop_session(%s): no mechanism opened the contactor — "
                    "no stop service, no charge-mode stop option, no "
                    "start/stop switch (a button only starts), no "
                    "<domain>.disable. Relying on _set_current(0) alone — "
                    "confirm your charger firmware treats 0 A as a stop "
                    "signal, not as a minimum hold, and that its current "
                    "entity can be written to 0.",
                    self.name,
                )
            else:
                _LOGGER.info(
                    "Charging session stopped for %s via %s",
                    self.name, stop_method,
                )
        except Exception as e:
            _LOGGER.error("Failed to stop session on %s: %s", self.name, e)

    # update_energy_target() removed (#553 review L1): zero callers, and a
    # mid-session set_energy write would overwrite the idle-guard register.


    def to_dict(self) -> Dict[str, Any]:
        d = super().to_dict()
        d.update({
            "min_current": self.min_current,
            "max_current": self.max_current,
            "phases": self.phases,
            "current_setpoint": self._current_setpoint,
            "session_active": self._session_active,
            "managed_externally": self._managed_externally,
        })
        return d


class BandedCurrentLoad(ComfortBandMixin, CurrentControlDevice):
    """(#1344) A LOAD (not a car) that SEM drives by amperes, with the
    comfort band. The load card shows Keep at / Extra from surplus / Run
    now past for every load, and the registry stores them; an ampere-driven
    load had no band to read them, so they did nothing. Its own class, so a
    charger never gains a band: only the registry's load path builds it.
    A heater rung (too cold, Keep at in its planned hour) asks for its full
    power: the maximum current on every phase."""

    def heater_full_w(self) -> float:
        """The watts of its maximum current — what a band run is sent."""
        return float(self.max_current) * float(self.phases) * float(self.voltage)

    @property
    def target_stale(self) -> bool:
        """A band run wants the full current, but the load still holds the
        smaller one it had while it followed the sun. Layer 3 then writes
        the run's power once."""
        if not self.is_active:
            return False
        if self.comfort_state not in ("forced", "willing"):
            return False
        return float(self._status.allocated_power_w or 0.0) < self.heater_full_w() - 1.0


class SetpointDevice(ControllableDevice):
    """Numerical setpoint device (heat pump temperature, battery charge).

    When surplus is available, the setpoint is boosted (e.g., +2C for heat pump).
    When surplus drops, the setpoint returns to normal.
    """

    def __init__(
        self,
        hass: HomeAssistant,
        device_id: str,
        name: str,
        rated_power: float,
        priority: int = 5,
        min_power_threshold: float = 0.0,
        entity_id: Optional[str] = None,
        power_entity_id: Optional[str] = None,
        climate_entity_id: Optional[str] = None,
        min_setpoint: float = 18.0,
        max_setpoint: float = 55.0,
        normal_setpoint: float = 21.0,
        boost_offset: float = 2.0,
        min_power_change_interval: float = 300.0,
        energy_entity_id: Optional[str] = None,
    ) -> None:
        super().__init__(
            hass, device_id, name, priority,
            min_power_threshold or rated_power,
            entity_id, power_entity_id,
            energy_entity_id=energy_entity_id,
        )
        self.rated_power = rated_power
        self.climate_entity_id = climate_entity_id
        self.min_setpoint = min_setpoint
        self.max_setpoint = max_setpoint
        self.normal_setpoint = normal_setpoint
        self.boost_offset = boost_offset
        self._boosted = False
        self._min_power_change_interval = min_power_change_interval
        #: (#1409) what the last boost write got: sent / refused / withheld / failed
        self.boost_answer: Optional[str] = None

    @property
    def device_type(self) -> DeviceType:
        return DeviceType.SETPOINT

    async def activate(self, available_watts: float) -> float:
        if not self.climate_entity_id:
            return 0.0

        target = min(self.max_setpoint, self.normal_setpoint + self.boost_offset)
        try:
            # (#1081) remembers the setpoint the unit shows before SEM moves it
            self.boost_answer = None
            sent = await self.sp_write_target("climate", self.climate_entity_id,
                                              target, purpose="boost")
            if not sent:
                if self.sp_refused_for(self.climate_entity_id, "boost"):
                    # (#1396) the unit refused it: not boosted, and the next
                    # try waits — no error line every cycle
                    self.boost_answer = "refused"
                    self._status.state = DeviceState.ERROR
                    self._status.error_message = "setpoint refused by the unit"
                else:
                    self.boost_answer = "withheld"
                # (#1409) refused, or withheld (observer): nothing moved, so
                # nothing is claimed
                return 0.0
            self.boost_answer = "sent"
            self._boosted = True
            self._status.state = DeviceState.ACTIVE
            self._status.current_consumption_w = self.rated_power
            self._status.allocated_power_w = self.rated_power
            self._status.last_activated = datetime.now()
            self._last_activated = self._status.last_activated  # (#644) unified clock
            self._status.activation_count += 1
            _LOGGER.info("Boosted %s setpoint to %.1f", self.name, target)
            return self.rated_power
        except Exception as e:
            self.boost_answer = "failed"
            _LOGGER.error("Failed to boost %s: %s", self.name, e)
            self._status.state = DeviceState.ERROR
            self._status.error_message = str(e)
            return 0.0

    async def deactivate(self) -> None:
        # (#1081) a memo outlives a restart that reset ``_boosted``
        if not self.climate_entity_id or not (self._boosted or self._sp_memo):
            return

        try:
            # (#1081) the setpoint the unit had, not the configured one; the
            # configured one only when nothing was remembered
            outcome = await self.sp_restore("setpoint restored")
            if outcome == "none":
                if not await self.sp_send_capped(  # (#1396) capped, direct
                        "climate", self.climate_entity_id, self.normal_setpoint):
                    return   # (#1409) withheld: the boost still stands
            elif outcome in ("unreadable", "withheld", "failed"):
                return   # the memo stays; the coordinator's sweep tries again
            self._boosted = False
            self._status.state = DeviceState.IDLE
            self._status.current_consumption_w = 0.0
            self._status.allocated_power_w = 0.0
            self._status.last_deactivated = datetime.now()
            self._last_deactivated = self._status.last_deactivated  # (#644) unified clock
            _LOGGER.info("Restored %s setpoint (%s)", self.name, outcome)
        except Exception as e:
            _LOGGER.error("Failed to restore %s setpoint: %s", self.name, e)
            self._status.state = DeviceState.ERROR
            self._status.error_message = str(e)

    async def adjust_power(self, available_watts: float) -> float:
        # Setpoint devices are either boosted or not
        if not self._is_power_change_allowed():
            return self._status.current_consumption_w
        if self.is_active:
            return self.get_current_consumption()
        return 0.0

    def to_dict(self) -> Dict[str, Any]:
        d = super().to_dict()
        d.update({
            "normal_setpoint": self.normal_setpoint,
            "boost_offset": self.boost_offset,
            "boosted": self._boosted,
        })
        return d


def surplus_device_from_spec(
    hass: HomeAssistant, device_id: str, spec: Dict[str, Any]
) -> "ControllableDevice":
    """Build a live surplus device from a stored/service spec (#569).

    Single source of truth for the three service-device build sites (the
    ``register_surplus_device`` handler, the registry's create path, and the
    restart-rehydrate path) so a new device type only has to be added here.

    ``spec["device_type"]`` selects the class (default ``"switch"``):

    - ``"climate"`` → :class:`ClimateDevice` (reads ``hvac_mode`` /
      ``target_temperature``);
    - anything else → :class:`SwitchDevice`.

    The caller still applies ``control_mode``, ``depends_on`` and goals — this
    only constructs the object.
    """
    dtype = (spec.get("device_type") or "switch").lower()
    name = spec.get("name") or device_id
    # (#744) A spec with no rating does not mean "1 kW" — it means UNKNOWN.
    # Pass the absence through so ``SwitchDevice`` applies (and labels) its
    # own placeholder; only the classes that have none of their own still
    # take the flat floor below.
    rated_power = spec.get("rated_power") or 0
    priority = spec.get("priority", 5)
    entity_id = spec.get("entity_id", "")
    power_entity_id = spec.get("power_entity_id")
    energy_entity_id = spec.get("energy_entity_id")
    # #600 — autodetect-FIRST: a kWh-only load device (energy sensor, no power
    # sensor) first tries to find a companion power sensor on the same device;
    # only when none exists does the device fall back to deriving power from the
    # energy counter (EnergyRateDeriver). A power sensor always beats derivation.
    if energy_entity_id and not power_entity_id:
        try:
            from ..ha_energy_reader import (
                _find_power_sensor_on_device, _POWER_DERIVE_RULES,
            )
            found = _find_power_sensor_on_device(
                hass, energy_entity_id, _POWER_DERIVE_RULES["load"],
            )
            if found:
                power_entity_id = found
        except Exception:  # noqa: BLE001 — best-effort autodetect
            pass
    # (#1409) A registration that names a rating is the user's own number.
    given = bool(rated_power and rated_power > 0)
    built: ControllableDevice
    if dtype == "climate":
        target = spec.get("target_temperature")
        built = ClimateDevice(
            hass=hass,
            device_id=device_id,
            name=name,
            rated_power=rated_power or DEFAULT_DEVICE_RATED_POWER,
            priority=priority,
            entity_id=entity_id,
            power_entity_id=power_entity_id,
            energy_entity_id=energy_entity_id,
            hvac_mode=spec.get("hvac_mode", "cool"),
            target_temperature=float(target) if target is not None else None,
            # (#705) thermal comfort band — optional, 0/"" = disengaged.
            comfort_entity=str(spec.get("comfort_entity", "") or ""),
            comfort_target=float(spec.get("comfort_target", 0.0) or 0.0),
            comfort_offset=float(spec.get("comfort_offset", 0.0) or 0.0),
            comfort_limit=float(spec.get("comfort_limit", 0.0) or 0.0),
        )
        built.rated_power_given = given
        return built
    # (#880) NOT a bare SwitchDevice. Every service-registered device comes
    # back through here at every restart, and the register_surplus_device
    # schema takes ``entity_id`` as a plain string — so a my-PV AC-THOR
    # registered by an automation got a SwitchDevice calling
    # ``homeassistant.turn_on`` on a ``number`` entity: no such service, the
    # error swallowed, the device parked in ERROR at 0 W. That IS the bug
    # this issue is about, on the one path its first fix did not reach.
    built = device_class_for_control(entity_id)(
        hass=hass,
        device_id=device_id,
        name=name,
        rated_power=rated_power,
        priority=priority,
        entity_id=entity_id,
        power_entity_id=power_entity_id,
        energy_entity_id=energy_entity_id,
    )
    built.rated_power_given = given
    return built


# (#880) Re-exported so `from .base import PowerSetpointDevice` works for the
# call sites that already import every other device class from here. The
# class lives in its own module: this file is already 3,900 lines.
from .power_setpoint import (  # noqa: E402,F401
    PowerSetpointDevice, device_class_for_control,
)
from ..coordinator.units import finite_float


#: (#1381, charger owner S4) entries kept in a device's command ledger
LEDGER_KEEP = 40


def prepare_command(self: Any, domain: str, service: str, payload: dict[str, Any],
                    *, undo: bool = False) -> Optional[dict[str, Any]]:
    """(#1381) The ledger entry for a write about to go out: the entity's
    state now, who asked, and whether SEM owes it back. Never raises."""
    try:
        prior = None
        entity = payload.get("entity_id")
        if isinstance(entity, str):
            try:
                st = self.hass.states.get(entity)
                prior = getattr(st, "state", None)
            except Exception:  # noqa: BLE001 — a missing state is no prior
                prior = None
            if not isinstance(prior, (str, int, float)) or isinstance(prior, bool):
                prior = None
        yielded = getattr(self, "external_yield", False) is True
        return {
            "domain": domain, "service": service, "data": dict(payload),
            "prior": prior, "at": time.time(),
            "source": "hand_back" if undo else str(
                getattr(self, "command_source", "") or ""),
            "klass": 1 if undo else int(getattr(self, "command_klass", 0) or 0),
            # SEM wrote to a charger it does not steer: the write is owed
            # back. Only the guard's stop reaches hardware that way (the
            # hand-back itself and the failsafe are not owed).
            "owed": bool(yielded and not undo
                         and getattr(self, "phase_guard_override", False) is True
                         and service != "set_failsafe"),
        }
    except Exception:  # noqa: BLE001 — recording never blocks a write
        _LOGGER.debug("command ledger prepare failed", exc_info=True)
        return None


def commit_command(self: Any, entry: Optional[dict[str, Any]]) -> None:
    """Append a write that returned to the device's ledger. Never raises."""
    if entry is None:
        return
    try:
        book = getattr(self, "command_ledger", None)
        if not isinstance(book, list):
            book = []
            self.command_ledger = book
        book.append(entry)
        del book[:-LEDGER_KEEP]
    except Exception:  # noqa: BLE001
        _LOGGER.debug("command ledger record failed", exc_info=True)
