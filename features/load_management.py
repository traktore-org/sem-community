"""Load management coordinator for SEM Solar Energy Management."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Mapping, Callable, Collection
from datetime import datetime, timedelta
from typing import Dict, List, Optional, Any, Tuple, TYPE_CHECKING, cast

from homeassistant.const import EVENT_HOMEASSISTANT_STOP
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from ..const import (
    DOMAIN,
    DEFAULT_TARGET_PEAK_LIMIT,
    DEFAULT_WARNING_PEAK_LEVEL,
    DEFAULT_EMERGENCY_PEAK_LEVEL,
    DEFAULT_PEAK_HYSTERESIS,
    DEFAULT_PEAK_LIMIT_UNLIMITED,
    WARNING_PEAK_RATIO,
    EMERGENCY_PEAK_RATIO,
    DEFAULT_LOAD_MANAGEMENT_ENABLED,
    DEFAULT_LOAD_SHEDDING_DELAY,
    DEFAULT_LOAD_RESTORE_DELAY,
    DEFAULT_MIN_ON_DURATION,
    DEFAULT_MIN_OFF_DURATION,
    LoadManagementState,
)
from ..devices.power_setpoint import SETPOINT_DOMAINS, setpoint_domain
from .device_axes import has_control_handle, may_actuate, user_hands_off
from . import shed_ledger as SL
from .load_device_discovery import LoadDeviceDiscovery
from ..consts.devices import load_phase
from .phase_shed import (
    DEFAULT_VOLTAGE_V,
    draws_on,
    order_candidates,
    relief_a,
)
from ..coordinator.units import finite_float
from ..utils.log_gate import log_on_change

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import Event
    from asyncio import Task

_LOGGER = logging.getLogger(__name__)


def month_start(moment: datetime) -> datetime:
    """(#1438) The first instant of ``moment``'s calendar month, in its
    own time zone."""
    return moment.replace(day=1, hour=0, minute=0, second=0, microsecond=0)


def same_month(a: datetime, b: datetime) -> bool:
    """(#1438) Two moments in one calendar month, each read in its own
    zone: a changed time zone does not start a new month."""
    return (a.year, a.month) == (b.year, b.month)


def _parse_month_start(raw: Any) -> Optional[datetime]:
    """(#1438) A saved month start as saved, with its own offset, so its
    month is the one it names. None when absent, broken or without a
    zone."""
    if not isinstance(raw, str):
        return None
    parsed = dt_util.parse_datetime(raw)
    if parsed is None or parsed.tzinfo is None:
        return None
    return month_start(parsed)

STORAGE_VERSION = 1
STORAGE_KEY = "load_management_devices"
LEDGER_KEY = SL.LEDGER_KEY

#: (#1381) Shed only when everything SEM may shed covers at least this share
#: of the need. Below it, switching loads off changes nothing that matters.
SHED_MIN_COVER_SHARE = 0.25

#: (#1419) The id prefix of the rows ``register_ev_charger`` writes.
CHARGER_ROW_PREFIX = "load_device_"


def is_charger_load_row(device_id: Any, info: Any) -> bool:
    """(#1419) Is this a per-charger row from ``register_ev_charger``?

    Two writers used the ``load_device_`` prefix: ``register_ev_charger``
    and the old pattern discovery, which took any ``switch.*`` it could pair
    with a power sensor by name. The second is gone. Its saved rows never
    reached the Devices card, so nobody could see them, mark them critical
    or set their Mode — and the peak shed switched them off (a camera's
    "enabled" switch, a bedroom plug). So the prefix alone says nothing:
    only a ``load_device_`` row whose type is ``ev_charger`` is a row SEM
    still makes. Every other one is a left-over and is not kept.
    """
    return (
        str(device_id).startswith(CHARGER_ROW_PREFIX)
        and isinstance(info, Mapping)
        and info.get("device_type") == "ev_charger"
    )


#: (#1419) Sources a row SEM still builds carries. A ``load_device_*`` row
#: with none of them (or with the old discovery's "pattern") is a left-over.
_CURRENT_ROW_SOURCES = frozenset({
    "unified_registry", "service_registration", "energy_dashboard"})


def is_old_found_row(device_id: Any, info: Any) -> bool:
    """(#1419) A row the old pattern discovery saved — decided by what the
    row says it is, not by its id alone: a service registration the user
    named ``load_device_pool`` is not one."""
    if not str(device_id).startswith(CHARGER_ROW_PREFIX):
        return False
    if is_charger_load_row(device_id, info):
        return False
    source = (info or {}).get("source") if isinstance(info, Mapping) else None
    return source not in _CURRENT_ROW_SOURCES


def resolved_control_type(control: Optional[Mapping[str, Any]]) -> str:
    """What the control's ENTITY can actually honour (#880).

    A control dict's ``type`` is whatever its writer declared, and three
    writers declare ``"switch"`` for any entity the user picked
    (``_service_lm_row``, the surplus-registration row, and
    ``async_set_manual_mapping``'s default argument). Hand a watt setpoint
    to that chain and it calls ``switch.turn_off`` on a ``number`` entity:
    no such service for that domain, nothing is written, and the load runs
    straight through a peak event. @jonasbkarlsson hit the surplus half of
    exactly this on a plain HA number helper.

    The entity's DOMAIN decides which service exists, so it is the ground
    truth and the declared type is a hint. Two declared types keep their
    identity because they carry semantics the domain cannot express:

    * ``current`` — an EV charger's amp knob. Also a ``number`` entity, but
      shedding writes AMPS and restoring deliberately hands the charger
      back to the EV planner rather than writing a value.
    * ``service`` — no entity at all; the call definition IS the control.

    Everything else resolves from the entity: ``number``/``input_number``
    become ``setpoint``, ``input_boolean`` stays itself, the rest are
    switches.
    """
    if not control:
        return ""
    declared = str(control.get("type") or "")
    if declared in ("current", "service", "none", "surplus"):
        return declared
    entity = str(control.get("entity") or "")
    domain = entity.split(".", 1)[0] if "." in entity else ""
    if domain in SETPOINT_DOMAINS:
        return "setpoint"
    if domain == "input_boolean":
        return "input_boolean"
    return declared or ("switch" if entity else "")


def setpoint_floor(attributes: Optional[Mapping[str, Any]]) -> float:
    """The lowest value a setpoint entity will accept — its shed target.

    An entity that declares no minimum sheds to zero. One that declares a
    non-zero minimum cannot be driven below it, so that IS its floor; the
    load keeps drawing that much and the caller is told what was written
    rather than that the device is off.
    """
    try:
        return float((attributes or {}).get("min", 0.0))
    except (TypeError, ValueError):
        return 0.0


def repair_ladder(
    target: float, warning: float, emergency: float
) -> tuple[float, float]:
    """The ONE rule for putting an out-of-order peak ladder back in order.

    (#872) #813 established that *a writer must leave a state its own form
    accepts*, and fixed the target writer. The warning and emergency writers
    kept storing what the options page then refused to save, so the store and
    the decision path held two different ladders — which is how RienduPre met
    a warning about numbers he had never typed together.

    Same repair, one definition, called by ``_effective_levels`` and by every
    writer, so "what is stored" and "what is used" cannot drift again.

    The dangerous end is a LOW emergency: ``emergency <= target`` makes the
    EMERGENCY branch win before SHEDDING is ever considered, so SEM dumps
    loads the moment the target is touched. A HIGH warning is merely a lost
    stage, repaired for symmetry.

    Repair lands on the install-flow ratios (#717) rather than on the target
    itself — clamping *to* the target would leave ``emergency == target`` and
    the ``>=`` branch would still win, making SHEDDING unreachable.
    """
    if warning >= target:
        warning = round(target * WARNING_PEAK_RATIO, 1)
    if emergency <= target:
        emergency = round(target * EMERGENCY_PEAK_RATIO, 1)
    return warning, emergency


#: (#1460) Per hass: ``{entry_id: frozenset}`` of every entity and service a
#: charger owns. Published by setup where it builds the chargers
#: (``publish_charger_owned``), with load management on or off; read by the
#: load manager's fence, ``ControllableDevice.send()`` and the shed ledger's
#: restore. Its own key, so code that treats ``hass.data[DOMAIN]`` values as
#: coordinators is unaffected.
CHARGER_OWNED_KEY = f"{DOMAIN}_charger_owned"

#: Attribute names of a charger device that hold an entity id or a service.
_OWNED_SUFFIXES = ("_entity", "_entity_id", "_service")


def charger_owned_targets(device: Any) -> frozenset[str]:
    """(#1460) Every entity id and service a charger device carries, whatever
    the brand calls the field: the attributes named ``entity_id`` or ending
    in ``_entity``, ``_entity_id`` or ``_service`` whose value names one.
    Read from the real device, so a new charger field is fenced without a
    second list to keep."""
    out = set()
    for name, value in (getattr(device, "__dict__", None) or {}).items():
        if not isinstance(value, str) or "." not in value:
            continue
        if name == "entity_id" or name.endswith(_OWNED_SUFFIXES):
            out.add(value.strip())
    return frozenset(out)


def charger_wiring_targets(read: Callable[..., Any] | None) -> frozenset[str]:
    """(#1460) The entities and services a charger's own settings name
    (``CHARGER_WIRING_KEYS``: its phase switch, start/stop services, …),
    read through setup's per-charger reader. Some of them live only in the
    settings, never on the device."""
    from ..hardware_detection import CHARGER_WIRING_KEYS
    out = set()
    for key in CHARGER_WIRING_KEYS:
        try:
            value = read(key)  # type: ignore[misc]  # a missing reader raises and is caught below
        except Exception:  # noqa: BLE001 — an unreadable key names nothing
            continue
        if isinstance(value, str) and "." in value and " " not in value.strip():
            out.add(value.strip())
    return frozenset(out)


def charger_config_targets(config: Any) -> frozenset[str]:
    """(#1460) What every charger in the SEM settings names — each charger
    row and the flat keys (the first charger's) — before any charger device
    exists. Setup publishes this first, ahead of load management and the
    first refresh; a stale flat key only fences more, never less."""
    cfg = config if isinstance(config, Mapping) else {}
    out = set(charger_wiring_targets(cfg.get))
    for row in cfg.get("ev_chargers") or ():
        if isinstance(row, Mapping):
            out.update(charger_wiring_targets(row.get))
    return frozenset(out)


def publish_charger_owned(hass: Any, entry_id: str, devices: Any,
                          extra: Collection[Any] = ()) -> frozenset[str]:
    """(#1460) THE charger-owned set for one SEM entry, built where setup
    builds its chargers (``__init__.py``), with load management on or off:
    every target each charger device carries plus ``extra`` (what the
    chargers' settings name, ``charger_wiring_targets``). Replaced whole on
    every setup, so a charger added or removed (both reload the entry) is
    in or out at once. Returns the set published."""
    owned: set[str] = set(t for t in (extra or ()) if isinstance(t, str) and t)
    for dev in devices or ():
        owned.update(charger_owned_targets(dev))
    book = getattr(hass, "data", None)
    if isinstance(book, dict):
        book.setdefault(CHARGER_OWNED_KEY, {})[entry_id] = frozenset(owned)
    return frozenset(owned)


def forget_charger_owned(hass: Any, entry_id: str) -> None:
    """(#1460) The entry is unloaded: its chargers own nothing any more."""
    book = getattr(hass, "data", None)
    if isinstance(book, dict):
        (book.get(CHARGER_OWNED_KEY) or {}).pop(entry_id, None)


def charger_owned(hass: Any) -> frozenset[str]:
    """(#1460) What every charger of every SEM entry owns. Empty when nothing
    was published (no charger, or a test ``hass`` without data)."""
    data = getattr(hass, "data", None)
    if not isinstance(data, dict):
        return frozenset()
    book = data.get(CHARGER_OWNED_KEY)
    if not isinstance(book, dict):
        return frozenset()
    out: set[str] = set()
    for owned in book.values():
        out.update(owned or ())
    return frozenset(out)


def _named_entities(data: Any) -> list[Any]:
    """Every entity id a service payload names (a string or a list)."""
    raw = (data or {}).get("entity_id") if isinstance(data, Mapping) else None
    items = raw if isinstance(raw, (list, tuple)) else [raw]
    return [str(e).strip() for e in items if isinstance(e, str) and "." in e]


def charger_fenced_targets(claimed: Any, domain: str, service: str,
                           data: Any) -> list[Any]:
    """(#1381 S7, #1460) THE charger fence: what this write names that a
    charger owns — each entity in the payload, or the service itself. Empty
    = the write may go. One rule for the load manager's ``_send``, the device
    send seam and the shed ledger's restore."""
    owned = set(claimed or ())
    hit = [e for e in _named_entities(data) if e in owned]
    if not hit and f"{domain}.{service}" in owned:
        hit = [f"{domain}.{service}"]
    return hit


def load_write_refusal(hass: Any, domain: str, service: str, data: Any,
                       claimed: Any) -> str:
    """(#1443, #1460) Why a write to a LOAD may not go out — ``"security"``
    (a camera, alarm panel, siren or lock: by service domain and by every
    entity named), ``"charger"`` (a charger owns a target) — or ``""``.
    The load manager's ``_send`` and the shed ledger's restore (which runs
    with load management off) ask this one rule."""
    from .load_device_discovery import is_security_control
    if is_security_control(
            hass, {"service": f"{domain}.{service}", "data": dict(data or {})},
            chosen=True):
        return "security"
    if charger_fenced_targets(claimed, domain, service, data):
        return "charger"
    return ""


class LoadManagementCoordinator:
    """Coordinate load management based on target peak limits."""

    def __init__(self, hass: HomeAssistant, config_entry: ConfigEntry) -> None:
        """Initialize load management coordinator."""
        self.hass = hass
        self.config_entry = config_entry
        self._store: Store[dict[str, Any]]
        self._store = Store(hass, STORAGE_VERSION, f"{DOMAIN}_{STORAGE_KEY}")

        # Load management settings — read the MERGED entry view (#692), the
        # same one the coordinator gets (__init__.py builds
        # ``{**entry.data, **entry.options}``). The install flow writes
        # ``target_peak_limit`` to entry.data; only an options-flow re-save
        # copies it to options. Reading options alone therefore enforced the
        # 5.0 kW default on every install that never re-saved — the user's
        # configured limit was silently ignored (live on TEST: data 6.0,
        # options absent, shedding armed at 5.0). The Mapping guard: HA's
        # real surfaces are MappingProxy (not dict); a stub entry's may be
        # anything — a surface that isn't a mapping contributes nothing.
        _data = getattr(config_entry, "data", None)
        _opts = getattr(config_entry, "options", None)
        _cfg = {
            **(_data if isinstance(_data, Mapping) else {}),
            **(_opts if isinstance(_opts, Mapping) else {}),
        }
        self._enabled = _cfg.get(
            "load_management_enabled", DEFAULT_LOAD_MANAGEMENT_ENABLED
        )
        self._target_peak_limit = _cfg.get(
            "target_peak_limit", DEFAULT_TARGET_PEAK_LIMIT
        )
        self._warning_level = _cfg.get(
            "warning_peak_level", DEFAULT_WARNING_PEAK_LEVEL
        )
        self._emergency_level = _cfg.get(
            "emergency_peak_level", DEFAULT_EMERGENCY_PEAK_LEVEL
        )
        # (#1528) fixed: the margin under the limit is no setting any more
        self._hysteresis = DEFAULT_PEAK_HYSTERESIS
        # (#716) Explicit "this install has no grid ceiling". Peak shedding
        # never escalates above NORMAL while this is set. Deliberately NOT
        # inferred from ``load_management_enabled`` or from a 0 limit: an
        # unlimited that can be reached by accident is how a 5 kW house got
        # handed a 10 kW EV slot (#638 finding #5). One boolean, one meaning.
        self._peak_unlimited = bool(
            _cfg.get("peak_limit_unlimited", DEFAULT_PEAK_LIMIT_UNLIMITED)
        )
        self._logged_ladder_repair = False
        # (#1021) The grid operator's temporary limit (§14a), kW, or None.
        # Set by the coordinator each cycle from the relay; NEVER persisted —
        # the user's saved limit above is untouched underneath it.
        self._operator_cap_kw: Optional[float] = None

        # Device management
        self._device_discovery = LoadDeviceDiscovery(hass)
        self._devices: Dict[str, Dict[str, Any]] = {}
        self._devices_shed: List[str] = []
        # (#896) what SEM switched off, on disk: a restart or a crash must
        # not leave a shed circuit off with nobody to restore it
        self._ledger = SL.ShedLedger(Store(hass, STORAGE_VERSION, f"{DOMAIN}_{LEDGER_KEY}"))
        self._shedding_now: set[str] = set()   # ids with a shed write in flight
        self._recover_noted: set[str] = set()  # observer: a held restore, said once
        # (#1419) shed rows that left the roster: put back from the ledger
        self._recover_due: set[str] = set()
        self._init_task: Task[None] | None
        self._init_task = None
        self._unsub_stop: Callable[[], None] | None
        self._unsub_stop = None

        # State tracking
        self._state = LoadManagementState.NORMAL
        self._last_shedding_time: Optional[datetime] = None
        self._last_restore_time: Optional[datetime] = None
        # EV current control removed — now handled by coordinator._execute_ev_control()

        # 15-minute rolling peak tracking
        self._peak_samples: List[Tuple[datetime, float]] = []  # (timestamp, grid_import_kw)
        self._consecutive_peak_15min: float = 0.0  # Current 15-min rolling average (kW)
        self._monthly_consecutive_peak: float = 0.0  # Highest 15-min peak this month (kW)
        self._monthly_peak_month: Optional[int] = None  # Track which month the peak belongs to
        #: (#1438) The start of the month the held peak belongs to — the
        #: power charge sensor's ``last_reset``. A new month starts when its
        #: first slot is booked (near 00:15 on the 1st), not at midnight, so
        #: the start moves with the peak, never with the clock. Set from now
        #: here and at load; a slot of an earlier month is not booked, so
        #: the start never moves back.
        self._monthly_peak_start: datetime = month_start(dt_util.now())

        # Callbacks for main coordinator
        self._update_callbacks: list[Any]
        self._update_callbacks = []

        # When True, skip _discover_devices() — UnifiedDeviceRegistry owns device list
        self._unified_registry_active = False

        # Observer mode: skip all hardware control (same merged view — the
        # switch writes options, so options still wins when present)
        self._observer_mode = _cfg.get("observer_mode", False)
        # (#1335) what the seam held back, newest last (as on a device)
        self.withheld_commands: List[Dict[str, Any]] = []
        # (#1084) the decision log, handed over by the coordinator each
        # cycle; None = record nothing
        self.decision_log = None

        # #433 — telemetry surface mirroring classifier_path /
        # dampening_path / legionella_path. Focus on the high-leverage
        # decision points: state transitions, action dispatch, and the
        # try/except catch that masks all errors. Not every if/elif
        # — the module has 118 branches and exhaustive attribution
        # would dwarf the actual logic.
        self._last_state_decision_path: str = "uninitialized"
        self._last_process_path: str = "uninitialized"
        self._last_action_path: str = "uninitialized"
        self._last_error_message: Optional[str] = None

        # (#896) The shed plan reads the LIVE meter, never the 15-minute
        # average the state machine reads: a shed cannot move a rolling
        # average for minutes, and judging the next shed against it is how
        # one circuit after another went dark (forum #30). ``process_peak_
        # update`` stores the reading every cycle; the plan's verdict and
        # numbers are telemetry beside ``action_path``.
        self._last_grid_import_w: float = 0.0
        self._shed_path: str = "uninitialized"
        self._shed_need_w: float = 0.0
        self._shed_sheddable_w: float = 0.0
        self._shed_futile: bool = False
        self._uncontrolled_w: float = 0.0
        self._futile_repair_open: bool = False
        # (#933) has this shedder reconciled the persistent Repair once?
        self._futile_reconciled: bool = False
        self._shed_notified: bool = False
        # (#1048) the phase guard's shed path: surplus-owned loads held for
        # a phase (device → phase), whether shed loads may return yet, the
        # cycle's verdict, and the episode's notification
        self._phase_held: Dict[str, str] = {}
        # …and this manager's own loads it switched off for a phase. Kept
        # HERE, not on the device row: a registry rebuild (a drag, a config
        # change, the re-discovery after a start) replaces the rows, and a
        # phase shed that read as a peak shed would come back before the
        # guard's latch clears.
        self._phase_shed_ids: Dict[str, str] = {}
        self._phase_may_restore: bool = True
        self._phase_shed_path: str = "clear"
        self._phase_notified: bool = False

    async def async_initialize(self) -> None:
        """Initialize the load management system."""
        try:
            # Load device configuration from storage
            await self._load_device_configuration()
            await self._ledger.async_load()
            self._unsub_stop = self.hass.bus.async_listen_once(
                EVENT_HOMEASSISTANT_STOP, self._async_on_ha_stop)

            # Schedule discovery with retry if result is incomplete
            async def _discovery_with_retry() -> None:
                initial_delay = 30
                retry_delay = 15
                max_retries = 3
                previous_count = len(self._devices)

                await asyncio.sleep(initial_delay)
                _LOGGER.info("Running initial device discovery...")
                await self._discover_devices()

                # Retry if discovery found fewer devices than we had in storage
                for attempt in range(1, max_retries + 1):
                    current_count = len(self._devices)
                    if current_count >= previous_count:
                        break
                    _LOGGER.info(
                        "Discovery incomplete: found %d devices but expected at least %d, "
                        "retry %d/%d in %ds",
                        current_count, previous_count, attempt, max_retries, retry_delay,
                    )
                    await asyncio.sleep(retry_delay)
                    await self._discover_devices()
                await self._recovery_loop()

            # Start discovery in background
            self._init_task = self.hass.async_create_task(_discovery_with_retry())

            _LOGGER.info(
                "Load management initialized: %s devices loaded from storage, "
                "target peak: %skW (device discovery will run in 30s)",
                len(self._devices), self._target_peak_limit,
            )
        except Exception as e:
            _LOGGER.error("Failed to initialize load management: %s", e)

    def is_enabled(self) -> bool:
        """Check if load management is enabled."""
        return cast(bool, self._enabled)

    async def _load_device_configuration(self) -> None:
        """Load device configuration and peak data from storage."""
        try:
            data = await self._store.async_load()
            if data:
                if "devices" in data:
                    # (#1419) A row pattern discovery saved is not loaded —
                    # see is_charger_load_row. If SEM had shed one, its
                    # ledger record still names the switch, and the
                    # start-up recovery puts it back.
                    saved = data["devices"] or {}
                    left = sorted(
                        did for did, info in saved.items()
                        if is_old_found_row(did, info)
                    )
                    self._devices = {
                        did: info for did, info in saved.items() if did not in left
                    }
                    if left:
                        from ..coordinator.repair_issues import (
                            raise_old_found_loads_removed,
                        )
                        raise_old_found_loads_removed(self.hass, [
                            (saved.get(did) or {}).get("friendly_name") or did
                            for did in left
                        ])
                        _LOGGER.info(
                            "Not loading %d old switch row(s) that SEM found by "
                            "name and nobody could set: %s",
                            len(left), ", ".join(left),
                        )
                    _LOGGER.debug("Loaded %s devices from storage", len(self._devices))

                # Restore monthly peak (only if same month)
                stored_month = data.get("monthly_peak_month")
                now = dt_util.now()
                current_month = now.month
                # (#1438) the saved month start names the year too; a store
                # from an older build has the month number only. A start of
                # this month is kept as saved: the sensor already told it.
                stored_start = _parse_month_start(data.get("monthly_peak_start"))
                same = (same_month(stored_start, now) if stored_start is not None
                        else stored_month == current_month)
                self._monthly_peak_start = (
                    stored_start if same and stored_start is not None
                    else month_start(now))
                if same:
                    self._monthly_consecutive_peak = data.get("monthly_consecutive_peak", 0.0)
                    self._monthly_peak_month = current_month
                    _LOGGER.info(
                        "Restored monthly peak: %.3f kW (month %d)",
                        self._monthly_consecutive_peak, current_month,
                    )
                else:
                    _LOGGER.info(
                        "Monthly peak reset: stored month %s != current %d",
                        stored_month, current_month,
                    )
        except Exception as e:
            _LOGGER.warning("Could not load device configuration: %s", e)
            self._devices = {}

    async def _save_device_configuration(self) -> None:
        """Save device configuration and peak data to storage."""
        try:
            data = {
                "devices": self._devices,
                "last_updated": dt_util.now().isoformat(),
                "monthly_consecutive_peak": self._monthly_consecutive_peak,
                "monthly_peak_month": self._monthly_peak_month,
                # (#1438) the month with its year: what the sensor says
                "monthly_peak_start": self._monthly_peak_start.isoformat(),
            }
            await self._store.async_save(data)
            _LOGGER.debug("Saved device configuration to storage")
        except Exception as e:
            _LOGGER.error("Failed to save device configuration: %s", e)

    async def _discover_devices(self) -> None:
        """Discover the Energy Dashboard's individual devices.

        Only used while the unified device registry is not active (it owns
        the device list once it is).

        (#1419) There was a second source: pattern discovery, which took any
        ``switch.*`` it could pair with a power sensor by name. Its rows never
        reached the Devices card, so the peak shed switched off loads nobody
        could see or set — and it still ran on 2.x, because this pass starts
        30 s after this manager does (#1106 moved that before the first
        refresh) while the flag that stops it is set only after the
        registry's own start. A load SEM may switch is one the user can see
        and set: the Energy Dashboard's, a charger's, or one registered by
        service.
        """
        if self._unified_registry_active:
            _LOGGER.debug("Skipping device discovery — UnifiedDeviceRegistry is active")
            return

        try:
            _LOGGER.info("Starting device discovery process...")

            all_discovered = await self._device_discovery.discover_from_energy_dashboard()
            _LOGGER.info("Energy Dashboard discovery: found %s devices", len(all_discovered))

            # Add new devices while preserving existing configuration
            for device_id, device_info in all_discovered.items():
                if device_id not in self._devices:
                    self._devices[device_id] = device_info
                    switch_info = device_info.get('switch_entity', 'no switch')
                    power_info = device_info.get('power_entity', 'no power sensor')
                    source = device_info.get('source', 'energy_dashboard')
                    _LOGGER.info("Added new device: %s (%s + %s) [source: %s]", device_id, switch_info, power_info, source)
                else:
                    # Update availability and power rating, preserve user settings
                    # NOTE: the user-editable axes (hands-off, critical,
                    # priority) are never overwritten from discovery. Capability
                    # (has_control_handle) IS discovery's to state — but it only
                    # arrives with a fresh row, so nothing to re-derive here.
                    existing = self._devices[device_id]
                    update = {
                        "is_available": device_info.get("is_available", True),
                        "power_rating": device_info.get("power_rating", 0.0),
                        "power_entity": device_info.get("power_entity"),
                        "energy_entity": device_info.get("energy_entity"),
                        "switch_entity": device_info.get("switch_entity") or existing.get("switch_entity"),
                        "source": device_info.get("source", "energy_dashboard"),
                    }
                    # Only set priority from discovery if the user hasn't customized it
                    if not existing.get("user_set_priority", False):
                        discovered_priority = device_info.get("priority")
                        if discovered_priority is not None:
                            update["priority"] = discovered_priority
                    existing.update(update)
                    _LOGGER.debug("Updated existing device: %s", device_id)

            # Save updated configuration
            await self._save_device_configuration()
            _LOGGER.info("Device discovery complete: %s total devices in system", len(self._devices))

            # Trigger callbacks to update coordinator and sensors
            self._trigger_callbacks()
            _LOGGER.info("Triggered coordinator update after device discovery")

        except Exception as e:
            _LOGGER.error("Device discovery failed: %s", e, exc_info=True)

    def _charger_claimed_entities(self) -> set[str]:
        """(#748, #1381 S7) Every entity owned by a registered EV charger — its
        current control / power sensor, its start/stop switch and its status
        sensor, and its service. ``_send`` refuses a write to any of them: a
        charger is written by the charger owner only. Reads the charger rows
        registered by ``register_ev_charger`` (device_type ``ev_charger``); an
        install with no charger yields an empty set. Never raises."""
        claimed: set[str] = set()
        try:
            for info in self._devices.values():
                if not isinstance(info, dict) or info.get("device_type") != "ev_charger":
                    continue
                for key in (
                    "switch_entity", "power_entity", "charger_service",
                    "start_stop_entity", "status_entity",
                    # (#1460) the start/stop service and the charge-mode
                    # select it is started and stopped with
                    "start_stop_service", "charge_mode_entity",
                ):
                    ent = info.get(key)
                    if ent:
                        claimed.add(ent)
        except Exception:  # pragma: no cover - defensive
            return claimed
        # (#1460) …and everything setup's chargers own (phase switch,
        # failsafe, energy target, services): the one published set
        claimed.update(charger_owned(self.hass))
        return claimed

    async def register_ev_charger(
        self,
        current_control_entity: str | None = None,
        power_entity: str | None = None,
        priority: int = 3,
        is_critical: bool = False,
        charger_service: str | None = None,
        charger_id: str = "ev_charger",
        charger_name: str = "EV Charger",
        start_stop_entity: str | None = None,
        status_entity: str | None = None,
        start_stop_service: str | None = None,
        charge_mode_entity: str | None = None,
    ) -> bool:
        """Register EV charger as a load management device.

        EV charger is special because it uses current control (number entity or service)
        instead of on/off (switch entity). When load shedding is needed,
        it sets current to 0A instead of turning off a switch.

        Args:
            current_control_entity: Number entity for charging current (e.g., number.keba_charging_current)
            power_entity: Sensor for charging power (e.g., sensor.keba_charging_power)
            priority: Priority level (1-10, higher = shed first). Default 3 = low priority
            is_critical: If True, never shed this device
            charger_service: Service for current control (e.g., "keba.set_current") - alternative to number entity
            charger_id: Per-charger id from ``ev_chargers[i].id`` (#436).
                Defaults to ``"ev_charger"`` for backward compatibility with
                pre-#436 single-charger installs (their storage key was
                ``load_device_ev_charger``; preserved here so saved
                priority / critical / controllable flags carry across).
            charger_name: Per-charger friendly name from
                ``ev_chargers[i].name`` (#436). Falls back to the
                control entity's friendly_name if unset.
            start_stop_service: (#1148) the charger's start or stop service,
                when it is started and stopped by service.
            charge_mode_entity: (#1148) the charge-mode select SEM starts and
                stops it with, if any.

        (#1148) A charger with no current control — SEM only starts and stops
        it, by switch, button, service or charge mode — is registered too, with
        ``control_type`` ``"start_stop"`` and no current control on its row.
        Before, it was refused with an ERROR at every start, and a row saved
        earlier kept its old control (e.g. a Zaptec site limit, #1144).
        """
        try:
            # #436: key on per-charger id. Pre-fix used a hardcoded
            # ``"load_device_ev_charger"`` so a multi-charger loop
            # caller overwrote the same entry N times — only the last
            # charger survived in the Load Priority card and peak
            # shedding throttled the wrong charger.
            device_id = f"load_device_{charger_id}"

            # (#1148) A current control is one way to act, not the only one.
            # A charger SEM only starts and stops (switch, button, service or
            # charge mode) passes the builder's gate (``charger_is_complete``,
            # #1095) and must get its row too: refusing it logged an ERROR at
            # every start and left a row saved earlier with its OLD control —
            # the Zaptec site limit (#1144). Its row is written below with no
            # current control, so a stale one is cleared.
            has_current_control = bool(current_control_entity or charger_service)
            has_start_stop = bool(
                start_stop_entity or start_stop_service or charge_mode_entity)
            if not has_current_control and not has_start_stop:
                _LOGGER.warning(
                    "EV charger %s has no current control and no start/stop "
                    "control; not registered for load management", charger_id,
                )
                return False

            # (#991) An absence read HERE is not an answer. Registration runs
            # inside SEM's setup, where ``hass.states.get()`` returns None for
            # every entity whose own integration has not finished loading —
            # "not published yet", never "does not exist". The old code spent
            # that absence on the spot and PERMANENTLY: it nulled the
            # configured number entity and fell back to ``charger_service``,
            # which a `number`-driven brand (alexmc1510's Victron EVCS) does
            # not have, so the row carried no control handle at all. Entity
            # ids are structural — ``refresh_runtime_config`` re-derives
            # scalars, not ids — so only a reload could put it back.
            #
            # The lesson was already learned once, a few lines up the same
            # setup loop: #763 moved ``_warn_missing_charger_entities`` 120 s
            # past warm-up after a registration-time read called onkelfu's
            # healthy wallbox switch missing. This second check kept the
            # setup-time read — and it is the one that also DISCARDS.
            #
            # So the question moves to where an answer can be wrong for one
            # cycle and right for the next. Two places already ask it, both
            # off the CONFIG rather than off this row:
            # ``CurrentControlDevice._set_current`` re-reads
            # ``current_entity_id`` on every write and falls back to
            # ``charger_service`` there, and #824's pre-flight owns the
            # Repair once the absence outlives warm-up. This row itself is
            # read by the Load Priority card and by #748's claimed-entity
            # set, not by an actuator — the load manager never sheds an
            # ``ev_charger`` row (#461-peak, ``_peak_managed_elsewhere``) —
            # so what the drop cost was a truthful card and a truthful log,
            # not a throttle. Here we only note it.
            if current_control_entity and not self.hass.states.get(current_control_entity):
                _LOGGER.debug(
                    "EV charger current control entity %s is not published yet "
                    "at registration — keeping it (#991); the per-cycle read "
                    "decides, and the deferred check (#763) reports it if it "
                    "is still missing past warm-up",
                    current_control_entity,
                )

            # Same for the power sensor — DEBUG, not WARNING: the deferred
            # #763 check covers ``ev_charging_power_sensor`` past warm-up and
            # is the one that may honestly call it missing (#991).
            if power_entity and not self.hass.states.get(power_entity):
                _LOGGER.debug(
                    "EV charger power entity %s is not published yet at "
                    "registration (#991)", power_entity,
                )

            # Get friendly name. Caller-supplied ``charger_name`` wins
            # (it's the user-chosen label from ``ev_chargers[i].name``);
            # fall back to the control entity's friendly_name if the
            # caller passed the default ``"EV Charger"`` placeholder.
            friendly_name = charger_name
            if friendly_name in (None, "EV Charger") and current_control_entity:
                current_state = self.hass.states.get(current_control_entity)
                if current_state:
                    friendly_name = current_state.attributes.get(
                        "friendly_name", charger_name or "EV Charger",
                    )

            # EV charger can draw up to 22 kW (32 A × 3 phases × 230 V).
            # WATTS — the LM row's one unit (#896), as the registry rows.
            max_power = 22000.0

            # Register as load management device
            # (#1148) The WHOLE row is replaced, never merged: a start/stop
            # charger's row carries no current control, so a control saved
            # under this id before (the site limit, #1144) goes with it.
            control_type = "current" if has_current_control else "start_stop"
            self._devices[device_id] = {
                "switch_entity": current_control_entity,  # Number entity (may be None)
                "charger_service": charger_service,  # Service-based control (e.g., "keba.set_current")
                "power_entity": power_entity,
                "device_type": "ev_charger",
                "description": (
                    f"EV Charger (Current Control) — {charger_id}"
                    if has_current_control
                    else f"EV Charger (Start/Stop) — {charger_id}"
                ),
                "friendly_name": friendly_name,
                "power_rating": max_power,
                "is_available": True,
                "priority": priority,
                "is_critical": is_critical,
                # (#780) a registered charger always has a control handle;
                # whether SEM may use it is control_mode's question.
                "has_control_handle": True,
                "user_hands_off": False,
                "is_controllable": True,  # LEGACY-WRITE (#780) — derived
                # "current": current control instead of a switch. (#1148)
                # "start_stop": no current control at all — nothing may write
                # a current for this row.
                "control_type": control_type,
                "charger_id": charger_id,  # #436: lets callers / card map back to ev_chargers[i].id
                # (#748) the charger's stop switch / status sensor. Stored so
                # pattern discovery can EXCLUDE them: a switch already claimed
                # as this charger's start/stop is not a smart plug, and without
                # this it was rediscovered as ``load_device_<slug>`` — the third
                # duplicate row. Kept even when None so the key always exists.
                "start_stop_entity": start_stop_entity,
                "status_entity": status_entity,
                # (#1460) fenced too: the start/stop service and the
                # charge-mode select
                "start_stop_service": start_stop_service,
                "charge_mode_entity": charge_mode_entity,
            }

            # Save configuration
            await self._save_device_configuration()

            control_method = (
                current_control_entity or charger_service
                or "start/stop: "
                f"{start_stop_entity or start_stop_service or charge_mode_entity}"
            )
            _LOGGER.info(
                "Registered EV charger for load management: %s "
                "(control: %s, power: %s, priority: %s, max: %skW)",
                device_id, control_method, power_entity, priority, max_power,
            )

            # Trigger callbacks to update sensors
            self._trigger_callbacks()

            return True

        except Exception as e:
            _LOGGER.error("Failed to register EV charger: %s", e, exc_info=True)
            return False

    def add_update_callback(self, callback: Callable[..., None]) -> None:
        """Add callback for updates."""
        self._update_callbacks.append(callback)

    def remove_update_callback(self, callback: Callable[..., None]) -> None:
        """Remove update callback."""
        if callback in self._update_callbacks:
            self._update_callbacks.remove(callback)

    @callback
    def _trigger_callbacks(self) -> None:
        """Trigger all update callbacks."""
        # ``cb``, not ``callback`` — the loop name shadowed HA's ``@callback``
        # decorator imported at module level for the rest of this function.
        for cb in self._update_callbacks:
            try:
                cb()
            except Exception as e:
                _LOGGER.error("Error in load management callback: %s", e)

    def _effective_levels(self) -> Tuple[float, float]:
        """Warning/emergency levels, repaired into order at READ time (#717).

        The ladder must be ``warning < target < emergency``. The options flow
        rejects anything else, but that is not the only writer: the
        ``set_option`` service writes arbitrary keys with no validation, and
        entries created before the flow validated could already hold an
        inverted ladder. Repairing here covers every writer plus stored
        history, and leaves the user's numbers untouched so they can put them
        back in order themselves.

        The dangerous end is a LOW emergency: ``emergency <= target`` makes the
        EMERGENCY branch win before SHEDDING is ever considered, so SEM dumps
        loads the moment the target is touched. A HIGH warning is merely a lost
        stage (the target check fires first), repaired for symmetry.

        Repair falls back on the same ratios the install flow derives from
        (#717), not on the target itself: clamping *to* the target would leave
        ``emergency == target``, and the EMERGENCY branch — which tests ``>=`` —
        would still win at the target, making SHEDDING unreachable. The ratios
        put each level back on its own side with a stage's worth of room.
        """
        # (#1021) Against the limit in force. Under the operator's limit the
        # warning moves below it (repair_ladder's ratio) and the emergency
        # level — the user's fuse — stays unless it sits under the limit.
        # That repair is the operator's doing, not a mistake to report.
        target = self._active_target_kw()
        warning, emergency = repair_ladder(
            target, self._warning_level, self._emergency_level
        )
        if getattr(self, "_operator_cap_kw", None) is not None:
            return warning, emergency
        if not self._logged_ladder_repair and (
            warning != self._warning_level or emergency != self._emergency_level
        ):
            self._logged_ladder_repair = True
            _LOGGER.warning(
                "Peak levels out of order (warning %.1f / target %.1f / emergency "
                "%.1f kW) — using %.1f / %.1f / %.1f for shedding decisions. "
                "Warning must be below the target and emergency above it; fix "
                "them under Configure → Load Management.",
                self._warning_level, target,
                self._emergency_level,
                warning, target, emergency,
            )
        return warning, emergency

    # ── (#1021) the one live limit ──────────────────────────────────────
    def set_operator_cap(self, cap_kw: Optional[float]) -> None:
        """(#1021) The grid operator's limit while its relay is on, or None.

        Temporary and never saved: a relay switching on and off must not
        overwrite the limit the user chose."""
        try:
            cap = float(cap_kw) if cap_kw is not None else None
        except (TypeError, ValueError):
            cap = None
        self._operator_cap_kw = cap if cap is not None and cap > 0 else None

    def _limit_active(self) -> bool:
        """Is there a limit to defend: the user's, or the operator's."""
        return (not self._peak_unlimited
                or getattr(self, "_operator_cap_kw", None) is not None)

    def _active_target_kw(self) -> float:
        """(#1021) THE limit every shedding decision defends: the user's,
        lowered by the operator's while its relay is on. The operator's
        holds even when the user has no limit of their own."""
        cap = getattr(self, "_operator_cap_kw", None)
        if cap is None:
            return float(self._target_peak_limit)
        if self._peak_unlimited:
            return cast(float, cap)
        return min(float(self._target_peak_limit), cap)

    async def update_target_peak_limit(
        self, new_limit: float, unlimited: bool | None = None
    ) -> None:
        """Update the target peak limit and persist to config entry.

        (#717 redesign) ``unlimited`` is optional so the two existing
        Configure-flow writers (which set the flag separately via the
        options flow's own submit path) keep working unchanged. The
        Control-tab slider is the one caller that passes both in the same
        atomic write — dragging to the MAX notch and letting go must not
        leave a half-applied state between two separate service calls.
        """
        self._target_peak_limit = new_limit
        new_options = {**self.config_entry.options, "target_peak_limit": new_limit}
        # (#813) Carry the ladder with the target. Raising the target past the
        # emergency level left the STORED config inverted: the decision path
        # repairs it in memory (``_effective_levels``) so shedding still
        # behaves, but the options page — rightly — then refuses to save what
        # SEM itself wrote, and the user meets "emergency must be above the
        # target" on a page they never touched (live on PROD at 6.0/6.0).
        # A writer must leave a state its own form accepts. Same ratios the
        # in-memory repair uses, so both agree on where the levels land.
        _warn = float(new_options.get("warning_peak_level",
                                      DEFAULT_WARNING_PEAK_LEVEL) or 0)
        _emerg = float(new_options.get("emergency_peak_level",
                                       DEFAULT_EMERGENCY_PEAK_LEVEL) or 0)
        # (#872) The same one rule the other two writers and the decision
        # path use — three writers open-coding it was how they drifted.
        _warn_fixed, _emerg_fixed = repair_ladder(new_limit, _warn, _emerg)
        if _emerg_fixed != _emerg:
            new_options["emergency_peak_level"] = _emerg_fixed
            self._emergency_level = _emerg_fixed
        if _warn_fixed != _warn:
            new_options["warning_peak_level"] = _warn_fixed
            self._warning_level = _warn_fixed
        if unlimited is not None:
            self._peak_unlimited = unlimited
            new_options["peak_limit_unlimited"] = unlimited
        # Persist to config_entry.options so value survives restart (#199)
        coordinator = getattr(self.config_entry, "runtime_data", None)
        if coordinator:
            # (#636b) the listener honors a SNAPSHOT (dict == new options,
            # recently armed) — the legacy bool True never matched and a
            # redundant reload followed every live-apply (seen 05:49:39).
            from homeassistant.util import dt as dt_util
            coordinator._skip_options_reload = dict(new_options)
            coordinator._skip_options_reload_armed_at = dt_util.utcnow().timestamp()
        self.hass.config_entries.async_update_entry(self.config_entry, options=new_options)
        _LOGGER.info(
            "Updated target peak limit to %skW%s", new_limit,
            "" if unlimited is None else f" (unlimited={unlimited})",
        )
        self._trigger_callbacks()

    async def update_warning_peak_level(self, new_level: float) -> None:
        """(#636) Live-apply + persist the warning peak level.

        (#872) Through the same repair the decision path uses, so a warning
        set above the target is never STORED above it — #813's rule, which
        until now only the target writer honoured.
        """
        if not getattr(self, "_peak_unlimited", False):
            repaired, _ = repair_ladder(
                self._target_peak_limit, new_level, self._emergency_level)
            if repaired != new_level:
                _LOGGER.warning(
                    "Warning peak level %.1f kW is not below the target "
                    "%.1f kW — storing %.1f kW instead, which is what "
                    "shedding would have used anyway.",
                    new_level, self._target_peak_limit, repaired,
                )
                new_level = repaired
        self._warning_level = new_level
        new_options = {**self.config_entry.options, "warning_peak_level": new_level}
        coordinator = getattr(self.config_entry, "runtime_data", None)
        if coordinator:
            # (#636b) the listener honors a SNAPSHOT (dict == new options,
            # recently armed) — the legacy bool True never matched and a
            # redundant reload followed every live-apply (seen 05:49:39).
            from homeassistant.util import dt as dt_util
            coordinator._skip_options_reload = dict(new_options)
            coordinator._skip_options_reload_armed_at = dt_util.utcnow().timestamp()
        self.hass.config_entries.async_update_entry(self.config_entry, options=new_options)
        _LOGGER.info("Updated warning peak level to %skW", new_level)
        self._trigger_callbacks()

    async def update_emergency_peak_level(self, new_level: float) -> None:
        """(#636) Live-apply + persist the emergency peak level.

        (#872) An emergency at or below the target makes the EMERGENCY branch
        win before SHEDDING is considered — SEM would dump loads the moment
        the target is touched. Repaired at the writer, not only in memory.
        """
        if not getattr(self, "_peak_unlimited", False):
            _, repaired = repair_ladder(
                self._target_peak_limit, self._warning_level, new_level)
            if repaired != new_level:
                _LOGGER.warning(
                    "Emergency peak level %.1f kW is not above the target "
                    "%.1f kW — storing %.1f kW instead; at or below the "
                    "target it would shed loads the moment the target is "
                    "reached.",
                    new_level, self._target_peak_limit, repaired,
                )
                new_level = repaired
        self._emergency_level = new_level
        new_options = {**self.config_entry.options, "emergency_peak_level": new_level}
        coordinator = getattr(self.config_entry, "runtime_data", None)
        if coordinator:
            # (#636b) the listener honors a SNAPSHOT (dict == new options,
            # recently armed) — the legacy bool True never matched and a
            # redundant reload followed every live-apply (seen 05:49:39).
            from homeassistant.util import dt as dt_util
            coordinator._skip_options_reload = dict(new_options)
            coordinator._skip_options_reload_armed_at = dt_util.utcnow().timestamp()
        self.hass.config_entries.async_update_entry(self.config_entry, options=new_options)
        _LOGGER.info("Updated emergency peak level to %skW", new_level)
        self._trigger_callbacks()

    async def update_device_priority(self, device_id: str, priority: int) -> None:
        """Update device priority."""
        if device_id in self._devices:
            self._devices[device_id]["priority"] = priority
            self._devices[device_id]["user_set_priority"] = True
            await self._save_device_configuration()
            _LOGGER.debug("Updated %s priority to %s (user-set)", device_id, priority)

    async def update_device_critical_status(self, device_id: str, is_critical: bool) -> None:
        """Update device critical status."""
        if device_id in self._devices:
            self._devices[device_id]["is_critical"] = is_critical
            await self._save_device_configuration()
            _LOGGER.debug("Updated %s critical status to %s", device_id, is_critical)

    async def async_set_hands_off(self, device_id: str, hands_off: bool) -> None:
        """The user's "never touch this load" toggle (#650) — PERMISSION (#780).

        It writes the permission axis and leaves the discovered capability
        alone. Pre-#780 it overwrote ``is_controllable``, so the row forgot a
        switch had ever been found for the appliance and anything asking "can
        this even be controlled?" got the user's preference back instead. The
        mixed key is still kept in step, derived, for readers on the old name.
        """
        if device_id in self._devices:
            row = self._devices[device_id]
            row["user_hands_off"] = bool(hands_off)
            row["is_controllable"] = (  # LEGACY-WRITE (#780) — derived
                has_control_handle(row) and not user_hands_off(row))
            await self._save_device_configuration()
            _LOGGER.debug("Updated %s hands-off to %s", device_id, hands_off)

    def _update_peak_tracking(self, grid_import_w: float) -> None:
        """Update the 15-minute rolling average the shed states key off.

        Called every coordinator cycle (~10s). The rolling average is the
        instrument for calm — it drives warning / shedding / emergency and
        their restore. It is NOT the billed peak: (#1069) that is booked by
        :meth:`record_closed_slot` from the utility's clock slots.

        Args:
            grid_import_w: Current grid import in Watts.
        """
        now = dt_util.now()
        grid_import_kw = grid_import_w / 1000.0

        # Add current sample
        self._peak_samples.append((now, grid_import_kw))

        # Remove samples older than 15 minutes
        cutoff = now - timedelta(minutes=15)
        self._peak_samples = [(t, v) for t, v in self._peak_samples if t >= cutoff]

        # Calculate 15-min rolling average
        if self._peak_samples:
            self._consecutive_peak_15min = round(
                sum(v for _, v in self._peak_samples) / len(self._peak_samples), 3
            )
        else:
            self._consecutive_peak_15min = 0.0

    def record_closed_slot(self, slot_start: datetime, average_kw: float) -> bool:
        """(#1069) Book one closed clock slot against the monthly peak.

        The bill averages fixed :00/:15/:30/:45 slots, so the monthly peak
        is the highest CLOSED slot — read from the coordinator's one slot
        tracker (``peak_guard.PeakSlotTracker``). It used to be the highest
        value of a free-sliding window, which reads a 10-minute spike across
        a boundary at twice what the bill sees. A slot of a new month starts
        that month's peak.

        (#1438) The month is the slot's month, with its year: the start
        ``monthly_peak_start`` publishes moves in the cycle the peak does.

        Returns True when the monthly peak changed (caller persists).
        """
        local = dt_util.as_local(slot_start)
        month = local.month
        if not same_month(local, self._monthly_peak_start):
            if local < self._monthly_peak_start:
                # (#1438) a slot of a month already over: booking it would
                # move the month back, and the sensor's start with it
                return False
            _LOGGER.info(
                "Monthly peak reset: previous month peak was %.3f kW",
                self._monthly_consecutive_peak,
            )
            self._monthly_peak_start = month_start(local)
            self._monthly_peak_month = month
            self._monthly_consecutive_peak = round(float(average_kw), 3)
            return True
        self._monthly_peak_month = month
        if float(average_kw) > self._monthly_consecutive_peak:
            self._monthly_consecutive_peak = round(float(average_kw), 3)
            return True
        return False

    async def process_peak_update(
        self,
        current_peak: float,
        consecutive_peak: float,
        ev_is_charging: bool = False,
        grid_import_w: float = 0,
        ev_power_w: float = 0,
        grid_import_known: bool = True,
        closed_slot: 'Optional[tuple[Any, ...]]' = None,
    ) -> None:
        """Process peak power update and manage loads accordingly.

        Args:
            current_peak: Current 15-minute rolling average peak (kW)
            consecutive_peak: Monthly peak for tracking/billing (kW)
            ev_is_charging: Whether EV should be actively charging (night charging active)
            grid_import_w: Current grid import in Watts (positive = importing)
            ev_power_w: Current EV charging power in Watts
        """
        if not self._enabled:
            self._last_process_path = "disabled_skip"
            return

        # (#896) The live meter is what the shed plan is judged against.
        #
        # (#925 audit) ...and when the meter is DARK, `grid_import_w` is the
        # reader's 0.0, which makes `need_w = max(0, 0 - aim_w)` zero and
        # the shed engine go idle — mid-emergency, for up to 150 s, while
        # the state machine independently knows the house is over target.
        # Fail-static rather than fail-dangerous (nothing already shed is
        # restored, that is gated on the smoothed average), but going blind
        # during a demand-charge event is precisely what this feature
        # exists to prevent.
        #
        # It is also a REGRESSION: the code #896 replaced judged the shed
        # against `current_peak`, the 15-minute rolling average, which
        # survives one dark sample by construction. #896 moved to the raw
        # meter for a good reason — "a shed cannot move a rolling average
        # for minutes" — and dropped the availability check on the way.
        # So: keep the live meter when we have it, fall back to the average
        # we always had when we do not.
        if grid_import_known:
            self._last_grid_import_w = float(grid_import_w or 0.0)
        else:
            self._last_grid_import_w = max(
                0.0, float(current_peak or 0.0) * 1000.0)

        # Update rolling peak tracking from actual grid import
        self._update_peak_tracking(grid_import_w)
        # (#1069) …and the billed peak from the slot that just closed, if any.
        if closed_slot is not None and self.record_closed_slot(*closed_slot):
            await self._save_device_configuration()

        try:
            # Clean up shed list: remove devices that powered off naturally
            self._cleanup_shed_list()
            await self._recover_left_rows()

            # Determine current state based on peak levels
            old_state = self._state
            new_state = self._determine_load_management_state(current_peak, consecutive_peak)

            # Handle state changes
            if new_state != self._state:
                await self._handle_state_change(self._state, new_state, current_peak)
                self._state = new_state
                self._last_process_path = f"state_changed:{old_state}_to_{new_state}"
            else:
                self._last_process_path = f"state_stable:{new_state}"

            # Execute load management based on current state
            await self._execute_load_management(current_peak, consecutive_peak)

            # EV charging current is now managed by coordinator._execute_ev_control()
            # via CurrentControlDevice — no duplicate control here.

            self._trigger_callbacks()

        except Exception as e:
            _LOGGER.error("Error in load management processing: %s", e)
            self._state = LoadManagementState.ERROR
            # Pre-#433 this catch-all set state=ERROR with no surface
            # signal beyond a log line. The path + last_error_message
            # now make WHICH error masked the load-shedding action
            # visible on the sensor.
            self._last_process_path = "error_caught"
            self._last_error_message = str(e)[:200]  # truncate runaway tracebacks

    # NOTE: update_ev_charging_current() has been removed.
    # EV charging current is now managed by the coordinator's _execute_ev_control()
    # method via CurrentControlDevice, providing a single-writer architecture.
    # The reactive headroom algorithm is embedded in _execute_ev_control().

    def get_state(self) -> str:
        """Get current load management state."""
        return self._state

    def _cleanup_shed_list(self) -> None:
        """Drop shed-list entries that are no longer ours to restore.

        A device may be removed from the list, or power off on its own (a
        cycle completes, the user turns it off). Keeping those in
        _devices_shed blocks state transitions and prevents correct
        accounting.

        (#896) "Off" alone is NOT "powered off on its own": a load SEM shed
        reads off — that is the shed working. #40's version evicted every
        shed load on the next cycle, so ``_restore_loads`` never had anything
        to restore and what SEM switched off stayed off (forum #30). A load
        is ours until it has RUN again since the shed (somebody switched it
        back on — ``_ran_since_shed``); a load that ran and then stopped on
        its own has nothing left for us to restore.
        """
        if not self._devices_shed:
            return

        stale = []
        for device_id in self._devices_shed:
            device_info = self._devices.get(device_id)
            if device_info is None:
                # Device was removed from the device list entirely.
                # (#1419) Its record is NOT forgotten: SEM switched it off,
                # and with the row gone nothing else would turn it back on
                # (the registry drops a row it no longer derives, and since
                # #1419 every old pattern row). The ledger names the entity;
                # the next recovery puts it back if it still shows the shed
                # value — a load changed by hand since is left alone.
                stale.append(device_id)
                self._recover_due.add(device_id)
                continue

            # (#649) Not ours to hold — evict regardless of on/off. A stale
            # entry (upgrade, or a mode flip made while the device was shed)
            # otherwise pins the state machine: a non-empty _devices_shed reads
            # as SHEDDING, so _restore_loads never runs, so the guard that drops
            # the entry is never reached, and genuinely LM-shed peak_only loads
            # stay off indefinitely. Only reachable when the owning engine has
            # the device back ON (an off device is cleaned below anyway).
            if self._peak_managed_elsewhere(device_info):
                stale.append(device_id)
                continue

            device_state = self._device_discovery.get_device_current_state(device_info)
            if device_state["is_on"]:
                device_info["_ran_since_shed"] = True
                # (#896) somebody switched it back on: it is theirs now, and
                # a later hand-off must not read as ours to restore
                self._ledger.drop_soon(device_id)
            elif device_state["current_power"] <= 0 and device_info.get("_ran_since_shed"):
                stale.append(device_id)

        for device_id in stale:
            self._devices_shed.remove(device_id)
            if device_id not in self._recover_due:
                self._ledger.drop_soon(device_id)
            self._phase_shed_ids.pop(device_id, None)   # (#1048)
            if device_id in self._devices:
                self._devices[device_id].pop("_ran_since_shed", None)
            _LOGGER.debug(
                "Cleaned %s from shed list (ran and stopped on its own / removed)",
                device_id,
            )
        if stale and not self._devices_shed:
            self._end_shed_episode()

    def _determine_load_management_state(self, current_peak: float, consecutive_peak: float) -> str:
        """Determine the appropriate load management state.

        Args:
            current_peak: Current 15-minute rolling average peak (kW)
            consecutive_peak: Monthly peak for tracking/billing (kW) - not used for decisions

        Note: We only react to current_peak to PREVENT it from becoming a new monthly peak.
        The consecutive_peak (monthly) is tracked separately for billing purposes only.

        State transitions:
        - NORMAL → WARNING: peak >= warning_level (4.5kW)
        - WARNING → SHEDDING: peak >= target_limit (5.0kW)
        - SHEDDING → EMERGENCY: peak >= emergency_level (6.0kW)
        - EMERGENCY → SHEDDING: peak < emergency_level
        - SHEDDING → NORMAL: peak <= (target_limit - hysteresis) OR peak < warning_level
        - WARNING → NORMAL: peak < warning_level

        Hysteresis applies at SHEDDING→NORMAL transition to prevent rapid cycling.
        If peak drops well below warning level, immediately restore to NORMAL.
        """
        # (#716) No grid ceiling declared → nothing to defend. Return NORMAL
        # before any threshold is consulted, so a stale level left in config
        # can't shed on an install that opted out.
        if not self._limit_active():
            self._last_state_decision_path = "peak_limit_unlimited_normal"
            return LoadManagementState.NORMAL

        warning_level, emergency_level = self._effective_levels()
        peak_to_check = current_peak
        target = self._active_target_kw()
        restore_threshold = target - self._hysteresis

        # Emergency state - immediate action required
        if peak_to_check >= emergency_level:
            self._last_state_decision_path = "emergency"
            return LoadManagementState.EMERGENCY

        # At or above target - must shed loads
        elif peak_to_check >= target:
            self._last_state_decision_path = "above_target_shedding"
            return LoadManagementState.SHEDDING

        # In warning zone (between warning and target)
        elif peak_to_check >= warning_level:
            # If we have devices shed and peak is still in warning zone,
            # stay in SHEDDING to allow controlled restoration
            # (#1048) a load shed for a phase is the guard's, not the peak's
            if any(not self._is_phase_shed(d) for d in self._devices_shed):
                self._last_state_decision_path = "warning_zone_keep_shedding"
                return LoadManagementState.SHEDDING
            self._last_state_decision_path = "warning_zone_clean"
            return LoadManagementState.WARNING

        # Below warning level
        else:
            # If peak is below warning level, always return to NORMAL
            # even if devices are still shed (they will be restored gradually)
            # This prevents the deadlock where devices stay shed indefinitely
            if peak_to_check <= restore_threshold:
                # Well below threshold - definitely NORMAL
                self._last_state_decision_path = "below_restore_threshold_normal"
                return LoadManagementState.NORMAL
            elif self._devices_shed:
                # Between restore_threshold and warning_level with devices shed
                # Allow restoration to proceed (return NORMAL to enable restore logic)
                #
                # NOTE (#433 audit, reviewer-flagged): with default
                # config (target=5.0, hysteresis=0.3, warning=4.5),
                # restore_threshold = 4.7 > warning_level = 4.5, so
                # this branch is **unreachable** — peaks satisfying
                # ``peak < warning_level`` (< 4.5) cannot
                # simultaneously satisfy ``peak > restore_threshold``
                # (> 4.7). It only fires when the user has configured
                # ``hysteresis > target - warning`` (an unusual but
                # valid setup). Telemetry exposes this so a future
                # audit can either fix the inverted-band config or
                # remove the branch.
                self._last_state_decision_path = "in_hysteresis_band_with_shed_devices_restore"
                return LoadManagementState.NORMAL
            else:
                self._last_state_decision_path = "in_hysteresis_band_clean_normal"
                return LoadManagementState.NORMAL

    async def _handle_state_change(self, old_state: str, new_state: str, current_peak: float) -> None:
        """Handle load management state changes."""
        _LOGGER.info(
            "Load management state change: %s → %s (peak: %skW, target: %skW)",
            old_state, new_state, round(current_peak, 2), self._active_target_kw(),
        )

        if new_state == LoadManagementState.EMERGENCY:
            _LOGGER.warning(
                "EMERGENCY load shedding triggered! Peak %skW exceeds emergency level %skW",
                round(current_peak, 2), self._emergency_level,
            )

    async def _execute_load_management(self, current_peak: float, consecutive_peak: float) -> None:
        """Execute load management actions based on current state.

        Sets ``self._last_action_path`` (#433) to one of:
        ``emergency_shedding`` / ``progressive_shedding`` /
        ``restore`` / ``no_action:<state>`` (WARNING / ERROR).
        """
        if self._state == LoadManagementState.EMERGENCY:
            self._last_action_path = "emergency_shedding"
            await self._emergency_load_shedding()
        elif self._state == LoadManagementState.SHEDDING:
            self._last_action_path = "progressive_shedding"
            await self._progressive_load_shedding(current_peak, consecutive_peak)
        elif self._state == LoadManagementState.NORMAL:
            self._last_action_path = "restore"
            await self._restore_loads()
        else:
            # WARNING / ERROR states intentionally take no action
            self._last_action_path = f"no_action:{self._state}"

    @staticmethod
    def _peak_managed_elsewhere(device_info: Dict[str, Any]) -> bool:
        """Does another engine already own this device's peak shed + restart?

        Two kinds, one rule — the load manager must not actuate a device whose
        run/stop decision belongs to a different writer, because the two engines
        keep SEPARATE shed state, anti-flicker and restore criteria and will
        fight each other:

        * **EV chargers** (#461-peak) — peak-managed by ``decide()`` / the night
          planner, actuated through the reconciler. Daytime charging is
          solar-driven (no grid peak) and the night grid top-up is already
          peak-aware (``ev_control._night_peak_managed_amps``).
        * **SURPLUS-mode loads** (#649) — the surplus controller receives
          ``peak_state`` every cycle and sheds its own actives (SHEDDING: one
          per cycle, EMERGENCY: all of them). Shedding them here too was
          survivable; RESTORING them was not. ``_restore_device`` turns the
          switch back on the moment the peak recedes — with zero surplus, and
          with surplus intent OFF — after which ``device_reconciler``
          classifies the load ``external_on`` ("don't fight the user") and it
          runs on grid all night. The comment at ``surplus_controller.py:155``
          has always claimed the load manager owns only ``peak_only``; this is
          the code finally saying the same thing.

        ``surplus_managed`` is set by the registry sync for devices actually
        registered with the surplus controller — a surplus-mode device that
        nothing else drives (no live controller object) stays ours to shed,
        so the exclusion can't silently orphan a load.
        """
        if device_info.get("device_type") == "ev_charger":
            return True
        return (
            device_info.get("control_mode") == "surplus"
            and bool(device_info.get("surplus_managed"))
        )

    async def _emergency_load_shedding(self) -> None:
        """EMERGENCY: shed toward the aim in one pass — several switches if
        the need says so, none if it does not. Bounded by the need, never by
        a timer (#896)."""
        await self._shed_toward("EMERGENCY")

    async def _progressive_load_shedding(self, current_peak: float, consecutive_peak: float) -> None:
        """SHEDDING: one switch per pass, then let the meter answer (#896).

        ``current_peak`` is the 15-minute average the state machine reads;
        the plan itself reads the live meter — see ``_shed_plan``."""
        await self._shed_toward("PROGRESSIVE")

    def _shed_plan(self) -> Dict[str, Any]:
        """What the meter asks for, and what SEM can answer with (#896).

        Three numbers, one verdict:

        * ``need_w`` — live grid import above the aim (target − hysteresis).
          Read from the METER, not from the 15-minute average: the average
          is the past, and no switch can undo the past. Under the aim → no
          need, whatever the average still says.
        * ``sheddable_w`` — the draw of everything SEM MAY shed: permitted,
          available, not critical, not already shed, and on. Anti-flicker-
          blocked loads count — they are still ours, just not yet. So do
          **surplus-managed** loads: the surplus controller sheds its own
          actives on the same SHEDDING/EMERGENCY state (#649 — one per
          cycle, then all of them). They are SEM's authority through the
          other engine; leaving them out filed a Repair naming kilowatts SEM
          was switching off on the very same cycle. ``surplus_engine_w`` is
          that share, so the path can say who is answering.
        * ``futile`` — even with all of that off the meter would sit above
          the TARGET. Then the peak belongs to a load SEM does not control
          (forum #30: an unmanaged EV) and shedding the house cannot fix
          it. Shed nothing; say so.

        ``candidates`` is the subset that can be thrown right now, highest
        priority number first — the order the drag list gives.
        """
        target_w = self._active_target_kw() * 1000.0
        aim_w = (self._active_target_kw() - float(self._hysteresis)) * 1000.0
        grid_import_w = float(self._last_grid_import_w)
        need_w = max(0.0, grid_import_w - aim_w)

        sheddable_w = 0.0
        surplus_engine_w = 0.0
        managed_charger_w = 0.0     # (#992) of the uncontrolled draw, ours
        candidates: List[Tuple[str, Dict[str, Any], float]] = []
        can_shed_now = {did for did, _ in self._get_devices_for_shedding()}
        for device_id, device_info in self._devices.items():
            if not may_actuate(device_info):
                continue
            # A charger's peak is decide()'s (#461-peak) and never drawn
            # from here; a surplus-managed load IS shed on this state, by the
            # surplus controller — its draw is authority, not a candidate.
            if device_info.get("device_type") == "ev_charger":
                # (#992, class 99) …but it still lands in ``uncontrolled_w``,
                # and the Repair built from that number told people to "add
                # the charger" they had already added. Count it separately, so
                # the message can tell a charger SEM MANAGES (whose peak is
                # decide()'s) from a load SEM was never given.
                managed_charger_w += max(
                    0.0, float(device_info.get("current_power_w", 0.0) or 0.0))
                continue
            if device_info.get("is_critical", False):
                continue
            if device_id in self._devices_shed:
                continue
            if not device_info.get("is_available", False):
                continue
            state = self._device_discovery.get_device_current_state(device_info)
            if not state.get("is_on"):
                continue
            draw_w = float(state.get("current_power") or 0.0)
            if not state.get("power_known", True):
                # Energy-only load, or a power entity that is dark right now:
                # ON is ON, and the rating is the best estimate of what the
                # switch would free. A MEASURED 0 (thermostat idle) stays 0
                # — the rating is no substitute for a reading that exists.
                draw_w = float(device_info.get("power_rating") or 0.0)
            if draw_w <= 0:
                continue
            sheddable_w += draw_w
            if self._peak_managed_elsewhere(device_info):
                surplus_engine_w += draw_w
            elif device_id in can_shed_now:
                candidates.append((device_id, device_info, draw_w))
        candidates.sort(key=lambda c: c[1].get("priority", 5), reverse=True)

        uncontrolled_w = grid_import_w - sheddable_w
        # (#1381) Too small to matter: everything SEM may shed would cover
        # less than SHED_MIN_COVER_SHARE of the need. Shedding then switches
        # loads off for no effect — the reporter's night: a camera, a bedroom
        # plug and a TV display (0.03 kW together) against a 10 kW car. The
        # ``futile`` test above misses it when the meter sits between the aim
        # and the target. Hold, without a Repair: nothing is wrong with setup.
        # Judged on the whole episode, not on what is left after each shed:
        # what SEM may still shed PLUS what it already holds off for this
        # excess. A shed that did not move the meter must not end shedding
        # (the next load still counts), and a shed/restore never changes the
        # sum, so the verdict cannot flap.
        too_small = (need_w > 0 and sheddable_w + self._shed_draw_w()
                     < SHED_MIN_COVER_SHARE * need_w)
        return {
            "grid_import_w": grid_import_w,
            "target_w": target_w,
            "need_w": need_w,
            "sheddable_w": sheddable_w,
            "surplus_engine_w": surplus_engine_w,
            "uncontrolled_w": uncontrolled_w,
            "managed_charger_w": managed_charger_w,
            "futile": need_w > 0 and uncontrolled_w > target_w,
            "too_small": too_small,
            "candidates": candidates,
        }

    async def _shed_toward(self, reason: str) -> None:
        """Shed until the meter's need is covered — and not one switch more.

        EMERGENCY throws as many switches as the need takes in one pass;
        PROGRESSIVE throws one and waits for the meter (the inter-shed delay
        inside ``_shed_device``). Both stop the moment the shed draw covers
        the need. A futile plan sheds nothing and files the Repair; the
        Repair is withdrawn the first pass the plan is not futile.
        """
        plan = self._shed_plan()
        self._shed_need_w = plan["need_w"]
        self._shed_sheddable_w = plan["sheddable_w"]
        self._uncontrolled_w = plan["uncontrolled_w"]
        self._shed_futile = plan["futile"]

        if plan["futile"]:
            self._shed_path = "futile"
            if not self._futile_repair_open:
                self._futile_repair_open = True
                from ..coordinator.repair_issues import raise_load_shed_futile
                raise_load_shed_futile(
                    self.hass,
                    grid_import_kw=plan["grid_import_w"] / 1000.0,
                    target_kw=plan["target_w"] / 1000.0,
                    uncontrolled_kw=plan["uncontrolled_w"] / 1000.0,
                    managed_charger_kw=plan.get("managed_charger_w", 0.0) / 1000.0,
                )
                _LOGGER.warning(
                    "Load shedding is futile: %.1f kW at the meter, %.1f kW is "
                    "everything SEM may shed — %.1f kW belongs to a load SEM does "
                    "not control (target %.1f kW). Shedding nothing.",
                    plan["grid_import_w"] / 1000.0, plan["sheddable_w"] / 1000.0,
                    plan["uncontrolled_w"] / 1000.0, plan["target_w"] / 1000.0,
                )
            await self._restore_if_too_small(plan)
            return

        # (#933) …and on the first reachable plan of this shedder's life: the
        # Repair is persistent and ``_futile_repair_open`` is not, so one a
        # predecessor filed (before a restart or an options reload) was
        # never withdrawn.
        if self._futile_repair_open or not self._futile_reconciled:
            self._futile_repair_open = False
            from ..coordinator.repair_issues import clear_load_shed_futile
            clear_load_shed_futile(self.hass)
        self._futile_reconciled = True

        if plan["need_w"] <= 0:
            self._shed_path = "held:under_aim"
            return

        if plan.get("too_small"):
            self._shed_path = "held:too_small"
            await self._restore_if_too_small(plan)
            return

        if self._observer_mode and plan["candidates"]:
            # The plan is made; the switch is not thrown. Name what was
            # withheld — a rig in observer mode must read as "withheld",
            # never as a shed delay that was not the reason.
            would, would_w = [], 0.0
            for device_id, _info, draw_w in plan["candidates"]:
                would.append(device_id)
                would_w += draw_w
                if would_w >= plan["need_w"] or reason != "EMERGENCY":
                    break
            self._shed_path = f"observer:withheld:{len(would)}"
            # (#1084) the withheld sheds, flagged as observed
            for device_id in would:
                self._log_shed(device_id, reason, shed=True, observer=True)
            _LOGGER.info(
                "Observer mode: %s shedding would turn off %s (need %.0f W)",
                reason, ", ".join(would), plan["need_w"],
            )
            return

        shed_w = 0.0
        shed_n = 0
        for device_id, _info, draw_w in plan["candidates"]:
            if shed_w >= plan["need_w"]:
                break
            if await self._shed_device(device_id, reason):
                shed_w += draw_w
                shed_n += 1
                if reason != "EMERGENCY":
                    break  # one per pass — the meter answers before the next
        if shed_n:
            self._shed_path = f"shed:{shed_n}"
            self._announce_shed_episode(plan)
        elif not plan["candidates"]:
            if plan["sheddable_w"] > plan["surplus_engine_w"]:
                self._shed_path = "waiting:anti_flicker"
            elif plan["surplus_engine_w"] > 0:
                self._shed_path = "waiting:surplus_controller"
            else:
                self._shed_path = "nothing_sheddable"
        else:
            self._shed_path = "waiting:shed_delay"
        _LOGGER.debug(
            "%s shedding: need %.0f W, sheddable %.0f W, shed %.0f W (%d) → %s",
            reason, plan["need_w"], plan["sheddable_w"], shed_w, shed_n, self._shed_path,
        )

    # -- a shed is never silent (#896) ------------------------------------

    def _announce_shed_episode(self, plan: Dict[str, Any]) -> None:
        """One persistent notification per episode, updated in place with
        every further shed, dismissed when the last load is restored; plus
        the bus event the mobile/notification layer listens on."""
        names = [
            self._devices.get(did, {}).get("friendly_name", did)
            for did in self._held_shed_ids()
        ]
        grid_kw = plan["grid_import_w"] / 1000.0
        target_kw = plan["target_w"] / 1000.0
        message = (
            f"SEM switched off {', '.join(names)} to hold the grid peak: "
            f"{grid_kw:.1f} kW at the meter against a {target_kw:.1f} kW target. "
            f"Loads come back one at a time once the peak has passed."
        )
        try:
            from homeassistant.components import persistent_notification
            persistent_notification.async_create(
                self.hass, message,
                title="Peak load shedding",
                notification_id="sem_load_shed",
            )
            self._shed_notified = True
        except Exception as e:  # noqa: BLE001
            _LOGGER.debug("shed notification failed: %s", e)
        try:
            self.hass.bus.async_fire(f"{DOMAIN}_notification", {
                "category": "alerts",
                "event": "load_shed",
                "devices": self._held_shed_ids(),
                "grid_import_kw": round(grid_kw, 2),
                "target_kw": round(target_kw, 2),
            })
        except Exception as e:  # noqa: BLE001
            _LOGGER.debug("shed event failed: %s", e)

    def _end_shed_episode(self) -> None:
        """The last shed load is back (or gone): take the notification down."""
        if not self._shed_notified:
            return
        self._shed_notified = False
        try:
            from homeassistant.components import persistent_notification
            persistent_notification.async_dismiss(self.hass, "sem_load_shed")
        except Exception as e:  # noqa: BLE001
            _LOGGER.debug("shed notification dismiss failed: %s", e)

    # -- (#1048) a phase over its limit sheds loads ------------------------

    def _is_phase_shed(self, device_id: str) -> bool:
        return device_id in self._phase_shed_ids

    def _phase_episode_open(self) -> bool:
        return bool(self._phase_held) or bool(self._phase_shed_ids)

    def _phase_overlay(self, device_id: str) -> Dict[str, Any]:
        """What the card shows for a load taken for a phase — from this
        manager's own record, so a rebuilt row still says why it is off."""
        phase = self._phase_shed_ids.get(device_id) or self._phase_held.get(device_id)
        return {"shed_reason": "PHASE", "shed_phase": phase} if phase else {}

    def _phase_candidates(self) -> List[Tuple[str, Dict[str, Any], float]]:
        """Every load that may answer for a phase: permitted, available,
        not critical, on and drawing. Chargers are the guard's own (it stops
        them before loads are asked); a surplus-owned load is a candidate too
        — it is HELD for its owner to back off, never switched from here."""
        rows: List[Tuple[str, Dict[str, Any], float]] = []
        for did, info in self._devices.items():
            if info.get("device_type") == "ev_charger":
                continue
            if not may_actuate(info) or info.get("is_critical", False):
                continue
            if did in self._devices_shed or did in self._phase_held:
                continue
            if not info.get("is_available", False):
                continue
            state = self._device_discovery.get_device_current_state(info)
            if not state.get("is_on"):
                continue
            draw_w = float(state.get("current_power") or 0.0)
            if not state.get("power_known", True):
                draw_w = float(info.get("power_rating") or 0.0)
            if draw_w > 0:
                rows.append((did, info, draw_w))
        return rows

    async def _throw_for_phase(self, device_id: str, info: Any, phase: str) -> bool:
        """Take one load off for ``phase``: hold a surplus-owned one for its
        owner (#649 — one writer per load), switch off one of ours."""
        if self._peak_managed_elsewhere(info):
            if self._observer_mode:
                return False
            self._phase_held[device_id] = phase
            info["shed_reason"] = "PHASE"
            info["shed_phase"] = phase
            _LOGGER.info("Phase %s over its limit: holding %s for its owner",
                         phase, info.get("friendly_name", device_id))
            return True
        if not self._can_shed_device(device_id, info):
            return False
        if await self._shed_device(device_id, "PHASE"):
            info["shed_phase"] = phase
            self._phase_shed_ids[device_id] = phase
            return True
        return False

    async def process_phase_guard(
        self, over: Dict[str, float], *, may_restore: bool,
        latched: Any = (), single_phase: bool = False,
        voltage_v: float = DEFAULT_VOLTAGE_V,
    ) -> Dict[str, Any]:
        """(#1048) A phase over its limit: take that phase's loads off.

        ``over`` is the guard's request this cycle — the phases still over
        after the chargers had their turn (or with no car to stop), by how
        many amps. For each, the loads known to draw on it go first, highest
        priority number first, until the amps they free cover the excess; one
        load of unknown phase per cycle when they cannot, so the meter says
        whether it helped. Critical loads, hands-off loads and chargers are
        never taken.

        While the guard's latch stands (``may_restore`` False) nothing taken
        here comes back, and the surplus-owned loads known to sit on a
        latched phase do not start. After it, one returns per restore delay:
        ours through the ordinary restore path, held ones released here.

        Returns the verdict for the guard's snapshot, with ``hold`` (no start)
        and ``shed`` (back off now) for the surplus controller.
        """
        self._phase_may_restore = bool(may_restore)
        for did in [d for d in self._phase_held if d not in self._devices]:
            self._phase_held.pop(did, None)
        for did in [d for d in self._phase_shed_ids if d not in self._devices_shed]:
            self._phase_shed_ids.pop(did, None)
        latched_phases = set(latched or ()) | set(over or {})
        thrown: List[str] = []
        if over:
            for phase, excess_a in sorted(over.items(), key=lambda kv: -kv[1]):
                known, unknown = order_candidates(
                    self._phase_candidates(), phase, single_phase=single_phase)
                freed = 0.0
                for did, info, draw_w in known:
                    if freed >= excess_a:
                        break
                    if await self._throw_for_phase(did, info, phase):
                        thrown.append(did)
                        freed += relief_a(info.get("phase"), draw_w, phase,
                                          single_phase=single_phase,
                                          voltage_v=voltage_v)
                if freed < excess_a:
                    for did, info, _draw_w in unknown:
                        if await self._throw_for_phase(did, info, phase):
                            thrown.append(did)
                            break
            if thrown:
                self._phase_shed_path = f"shed:{len(thrown)}"
                self._announce_phase_episode(over, thrown)
            elif self._observer_mode:
                self._phase_shed_path = "observer:withheld"
            else:
                self._phase_shed_path = "nothing_on_phase"
        elif not may_restore:
            self._phase_shed_path = "held:latch"
        elif self._phase_held:
            if (not self._last_restore_time
                    or dt_util.now() - self._last_restore_time
                    >= timedelta(seconds=DEFAULT_LOAD_RESTORE_DELAY)):
                did = sorted(self._phase_held,
                             key=lambda d: self._devices.get(d, {}).get("priority", 5),
                             reverse=True)[0]
                self._phase_held.pop(did, None)
                info = self._devices.get(did) or {}
                info.pop("shed_reason", None)
                info.pop("shed_phase", None)
                self._last_restore_time = dt_util.now()
                self._phase_shed_path = f"released:{did}"
                _LOGGER.info("Phase guard recovered: %s may run again",
                             info.get("friendly_name", did))
            else:
                self._phase_shed_path = "waiting:restore_delay"
        else:
            self._phase_shed_path = "clear"
        if not self._phase_episode_open():
            self._end_phase_episode()

        hold: Dict[str, str] = dict(self._phase_held)
        if not may_restore:
            for did, info in self._devices.items():
                if did in hold or not self._peak_managed_elsewhere(info):
                    continue
                if info.get("device_type") == "ev_charger":
                    continue
                # an unknown load draws on no phase here (unless the supply
                # has only one): its starts are not held on a guess
                p = load_phase(info.get("phase"))
                for ph in sorted(latched_phases):
                    if draws_on(p, ph, single_phase=single_phase):
                        hold[did] = ph
                        break
        return {
            "over": dict(over or {}),
            "thrown": thrown,
            "latched": sorted(latched_phases),
            "hold": hold,
            "shed": dict(self._phase_held),
            "path": self._phase_shed_path,
        }

    def _announce_phase_episode(self, over: Dict[str, float], thrown: List[str]) -> None:
        """One persistent notification per episode, like the peak's (#896),
        and the bus event the notification layer listens on."""
        names = [self._devices.get(d, {}).get("friendly_name", d) for d in thrown]
        phases = ", ".join(f"{p} {a:.1f} A over" for p, a in sorted(over.items()))
        message = (
            f"SEM switched off {', '.join(names)}: {phases} its limit. "
            f"They come back once every phase has had its margin back for "
            f"the phase guard's recovery cycles."
        )
        try:
            from homeassistant.components import persistent_notification
            persistent_notification.async_create(
                self.hass, message, title="Phase over its limit",
                notification_id="sem_phase_shed",
            )
            self._phase_notified = True
        except Exception as e:  # noqa: BLE001
            _LOGGER.debug("phase shed notification failed: %s", e)
        try:
            self.hass.bus.async_fire(f"{DOMAIN}_notification", {
                "category": "alerts",
                "event": "phase_shed",
                "devices": list(thrown),
                "over_a": {p: round(a, 1) for p, a in over.items()},
            })
        except Exception as e:  # noqa: BLE001
            _LOGGER.debug("phase shed event failed: %s", e)

    def _end_phase_episode(self) -> None:
        if not self._phase_notified:
            return
        self._phase_notified = False
        try:
            from homeassistant.components import persistent_notification
            persistent_notification.async_dismiss(self.hass, "sem_phase_shed")
        except Exception as e:  # noqa: BLE001
            _LOGGER.debug("phase shed notification dismiss failed: %s", e)

    # ── (#896) restore what SEM shed: unload, HA stop, restart, crash ───

    #: recovery after a start: how many passes, and the pause between them
    #: (an entity's integration may come up minutes after SEM)
    _RECOVERY_PASSES = 20
    _RECOVERY_PAUSE_S = 30
    _WRITE_TIMEOUT_S = 10   # one hung device must not delay the rest

    def _ledger_probe(self, device_info: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """The record for a shed about to happen, or None when there is
        nothing a restart could put back (a charger: its own loop restores it;
        a service call: no readable state to check against)."""
        control = device_info.get("control")
        if control:
            kind = resolved_control_type(control)
            if kind == "service":
                return self._probe_service(control)
            entity = control.get("entity")
            if not entity or kind not in ("switch", "input_boolean", "setpoint"):
                return None
            return self._probe_entity(kind, entity)
        if device_info.get("control_type") in ("current", "start_stop"):
            return None
        entity = device_info.get("switch_entity")
        return self._probe_entity("switch", entity, entity.split(".")[0]) if entity else None

    @staticmethod
    def _probe_service(control: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """(#1443) The record for a shed through a service call: the call
        that puts it back. A ``current`` control stays the charger's (its own
        loop restores it); a service with no usable name leaves no record."""
        parts = str(control.get("service") or "").split(".", 1)
        if len(parts) != 2 or not all(parts):
            return None
        param = control.get("param", "current")
        return SL.make_service_record(
            parts[0], parts[1], {param: control.get("restore_value", 16)})

    def _probe_entity(self, kind: str, entity: str, domain: Optional[str] = None) -> dict[str, Any] | None:
        state = self.hass.states.get(entity)
        if state is None:
            return None
        if kind == "setpoint":
            try:
                found = finite_float(state.state)
            except (TypeError, ValueError):
                return None
            return SL.make_record(
                SL.KIND_SETPOINT, setpoint_domain(entity), entity, found=found,
                shed_value=setpoint_floor(getattr(state, "attributes", None)))
        if str(state.state).lower() not in ("on", "true", "1"):
            return None
        return SL.make_record(SL.KIND_SWITCH, domain or kind, entity, found_on=True)

    async def _recover_one(self, device_id: str, *, needs_device: bool) -> str:
        """One record: put the load back if it still shows the shed value.
        Returns "restored", "dropped", "wait" or "held". One write at most."""
        rec: Any
        rec = self._ledger.records.get(device_id)
        if rec is None:
            return "dropped"
        if device_id in self._shedding_now or (
                device_id in self._devices_shed and needs_device):
            return "held"     # a live shed owns it; a start-up pass leaves it
        # (#1443) A load the surplus engine owns NOW is its engine's to
        # restart, on its own criteria (#649): writing it back here is the
        # all-night-on-grid failure. The record has done its job.
        info = self._devices.get(device_id)
        if info is not None and self._peak_managed_elsewhere(info):
            await self._ledger.async_drop(device_id)
            return "dropped"
        # (arch audit 3A) SEM control was turned off since the shed: Off means
        # off, so the record is dropped with no write.
        if info is not None and not may_actuate(info):
            await self._ledger.async_drop(device_id)
            _LOGGER.info("Not restoring %s: SEM control is off for it now",
                         info.get("friendly_name", device_id))
            return "dropped"
        # A device missing from the roster (removed since, or not rebuilt yet)
        # is no reason to drop: the record holds the entity and the prior
        # state, and an off load is worse than a stale record.
        verdict, call = SL.resolve(rec, self.hass.states.get(rec.get("entity")))
        if verdict == SL.WAIT:
            return "wait"
        if verdict == SL.DROP or call is None:
            await self._ledger.async_drop(device_id)
            return "dropped"
        age = SL.age_of(rec)
        if age is not None and age > SL.STALE_AFTER:
            _LOGGER.warning("Restoring %s from a shed record %s old — it still "
                            "shows the shed value", rec.get("entity"), age)
        if self._observer_mode and device_id in self._recover_noted:
            return "held"     # said once already; nothing written, record kept
        self._recover_noted.add(device_id)
        from ..utils.answered_call import AnotherWriteOut
        try:
            # (#1362) the wait is bounded, the write is not cancelled: a
            # wait cut short killed a slow restore
            sent = await self._send(device_id, *call,
                                    answer_s=self._WRITE_TIMEOUT_S)
        except (TimeoutError, AnotherWriteOut) as exc:
            _LOGGER.warning("Restoring %s timed out (%s) — one hung device "
                            "must not hold the rest", rec.get("entity"),
                            str(exc) or type(exc).__name__)
            return "held"
        if not sent:
            return "held"     # observer mode: nothing written, record kept
        self._recover_noted.discard(device_id)
        self._after_recovered(device_id)
        await self._ledger.async_drop(device_id)
        return "restored"

    def _after_recovered(self, device_id: str) -> None:
        self._log_shed(device_id, "RESTORE", shed=False)
        if device_id in self._devices_shed:
            self._devices_shed.remove(device_id)
        self._phase_shed_ids.pop(device_id, None)
        # the normal restore's anti-flicker hold, for a recovered load too
        self._last_restore_time = dt_util.now()
        if device_id in self._devices:
            self._devices[device_id]["last_turned_on"] = dt_util.now()
            self._devices[device_id].pop("shed_reason", None)
            self._devices[device_id].pop("_ran_since_shed", None)
        _LOGGER.info("Restored %s from the shed ledger",
                     (self._devices.get(device_id) or {}).get("friendly_name", device_id))

    async def async_sync_observer(self, observer: bool) -> None:
        """(#896) The cycle's observer flag. When watch-only ends, one
        recovery pass puts back what SEM shed before it began."""
        was, self._observer_mode = self._observer_mode, bool(observer)
        if was and not self._observer_mode and self._ledger.records:
            self._recover_noted.clear()
            await self.async_recover_pass()

    async def async_sync_enabled(self, enabled: bool) -> None:
        """(#896) Load management switched OFF at runtime: shedding stops, and
        what SEM already shed goes back — same hand-change rule, same gate."""
        was, self._enabled = self._enabled, bool(enabled)
        if not self._enabled:
            # (#1559) Off, nothing updates the state again
            # (``process_peak_update`` returns first), and the car's peak
            # clamp reads it every cycle: a SHEDDING left here held the car
            # at its minimum until the next restart.
            self._state = LoadManagementState.NORMAL
        if not self._enabled and (was or self._ledger.records):
            await self.async_restore_all_shed()

    async def async_recover_pass(self) -> int:
        """One sweep after a start. Returns the records still waiting."""
        for device_id in list(self._ledger.records):
            try:
                await self._recover_one(device_id, needs_device=True)
            except Exception:  # noqa: BLE001 — one load must not stop the rest
                _LOGGER.warning("Shed recovery failed for %s", device_id, exc_info=True)
        return len(self._ledger.records)

    async def _recover_left_rows(self) -> None:
        """(#1419) Put back what SEM shed on a row that left the roster.

        ``_cleanup_shed_list`` queues them. One record each, the same rule
        as after a start: only while the entity still shows the shed value.
        A record that cannot be read or written yet (dark entity, observer
        mode) stays queued; a failing one goes to the start-up recovery.
        """
        for device_id in list(self._recover_due):
            try:
                verdict = await self._recover_one(device_id, needs_device=False)
            except Exception:  # noqa: BLE001 — one load must not stop the rest
                _LOGGER.warning("Shed recovery failed for %s", device_id, exc_info=True)
                verdict = "dropped"
            if verdict in ("restored", "dropped"):
                self._recover_due.discard(device_id)

    async def _recovery_loop(self) -> None:
        for _ in range(self._RECOVERY_PASSES):
            if not self._ledger.records or not await self.async_recover_pass():
                return
            if not self._devices:
                _LOGGER.debug("Shed recovery: no devices known yet")
            await asyncio.sleep(self._RECOVERY_PAUSE_S)
        if self._ledger.records:
            _LOGGER.warning("Shed ledger: %d load(s) never became readable: %s",
                            len(self._ledger.records), sorted(self._ledger.records))

    async def async_restore_all_shed(self) -> int:
        """Unload / HA stop: turn back on what SEM shed, one at a time,
        through the observer gate. Returns how many were written."""
        done = 0
        for device_id in list(self._ledger.records):
            try:
                if await self._recover_one(device_id, needs_device=False) == "restored":
                    done += 1
            except Exception:  # noqa: BLE001 — teardown must finish
                _LOGGER.warning("Could not restore %s on shutdown", device_id, exc_info=True)
        return done

    async def _async_on_ha_stop(self, _event: Event | None = None) -> None:
        self._unsub_stop = None
        await self.async_restore_all_shed()

    async def async_shutdown(self) -> int:
        """Unload: stop the start-up tasks, then restore what SEM shed."""
        if self._unsub_stop is not None:
            self._unsub_stop()
            self._unsub_stop = None
        task, self._init_task = self._init_task, None
        if task is not None and hasattr(task, "cancel"):
            task.cancel()
        return await self.async_restore_all_shed()

    def _handed_back(self, device_id: str) -> bool:
        """(#1419) Has somebody switched this shed load back on since?

        ``_cleanup_shed_list`` marks it (``_ran_since_shed``) and drops its
        ledger record: it is theirs now. It stays on the shed list until the
        peak is over, so SEM does not shed it again meanwhile — but SEM no
        longer holds it off, so it is not shown as shed.
        """
        return bool((self._devices.get(device_id) or {}).get("_ran_since_shed"))

    def _held_shed_ids(self) -> List[str]:
        """(#1419) The shed loads SEM still holds off — the ones to show."""
        return [d for d in self._devices_shed if not self._handed_back(d)]

    def _release_handed_back(self) -> None:
        """(#1419) The peak is over: a load handed back leaves the list
        without a write — on, it needs nothing; off again, that was their
        choice too. Before this it stayed listed, and as ``_restore_loads``
        tries one load per pass and a load that is on can never be
        "restored", every other shed load stayed off behind it."""
        released = [
            d for d in self._devices_shed
            if self._handed_back(d)
            and (self._phase_may_restore or not self._is_phase_shed(d))
        ]
        for device_id in released:
            self._devices_shed.remove(device_id)
            self._ledger.drop_soon(device_id)
            self._phase_shed_ids.pop(device_id, None)
            info = self._devices.get(device_id) or {}
            for key in ("_ran_since_shed", "shed_reason", "shed_phase"):
                info.pop(key, None)
            _LOGGER.info(
                "%s was switched back on by hand while shed — no longer held",
                info.get("friendly_name", device_id),
            )
        if released and not self._devices_shed:
            self._end_shed_episode()
        if released and not self._phase_episode_open():
            self._end_phase_episode()

    async def _restore_if_too_small(self, plan: Dict[str, Any]) -> None:
        """(#1381) What SEM already shed for this excess comes back when it
        cannot matter: the state stays SHEDDING as long as a large load runs
        (a 10 kW car), so the NORMAL-only restore never came and the cameras
        stayed off for three hours. Back one at a time, with the usual
        restore delay and anti-flicker checks, and only while the shed loads
        plus everything still sheddable cover less than the share — so a
        restored load is never shed again by the next pass."""
        if not self._devices_shed or plan["need_w"] <= 0:
            return
        if plan.get("too_small"):
            self._shed_path = "restore:too_small"
            await self._restore_loads()

    def _shed_draw_w(self) -> float:
        """(#1381) What the loads SEM holds off for the peak drew before:
        their last reading, else their rating. Loads shed for a phase are the
        guard's and not counted."""
        total = 0.0
        for did in self._devices_shed:
            if self._is_phase_shed(did):
                continue
            info = self._devices.get(did) or {}
            for key in ("shed_draw_w", "power_rating"):
                try:
                    v = float(info.get(key) or 0.0)
                except (TypeError, ValueError):
                    v = 0.0
                if v > 0:
                    total += v
                    break
        return total

    async def _restore_loads(self) -> None:
        """Restore loads that were shed."""
        if not self._devices_shed:
            return
        self._release_handed_back()
        if not self._devices_shed:
            return

        # Check if enough time has passed since last restore
        if (self._last_restore_time and
            dt_util.now() - self._last_restore_time < timedelta(seconds=DEFAULT_LOAD_RESTORE_DELAY)):
            return

        # Restore devices in reverse priority order (low priority restored first)
        # (#1048) — but a load shed for a phase waits for the guard's latch:
        # the house's peak being fine says nothing about the fuse.
        devices_to_restore = sorted(
            (d for d in self._devices_shed
             if self._phase_may_restore or not self._is_phase_shed(d)),
            key=lambda device_id: (self._devices.get(device_id) or {}).get("priority", 5),
            reverse=True
        )

        for device_id in devices_to_restore:
            await self._restore_device(device_id)
            # Restore one device at a time to avoid sudden peak
            break

    def _can_shed_device(self, device_id: str, device_info: Dict[str, Any]) -> bool:
        """Check if device can be turned off (anti-flicker check)."""
        if not self._is_device_currently_on(device_info):
            return False

        # Check minimum on duration
        last_turned_on = device_info.get("last_turned_on")
        if last_turned_on:
            time_on = (dt_util.now() - last_turned_on).total_seconds()
            min_duration = device_info.get("min_on_duration", DEFAULT_MIN_ON_DURATION)
            if time_on < min_duration:
                _LOGGER.debug(
                    "Device %s cannot be shed yet (on for %ss, min: %ss)",
                    device_id, round(time_on), min_duration,
                )
                return False

        return True

    def _can_restore_device(self, device_id: str, device_info: Dict[str, Any]) -> bool:
        """Check if device can be turned on (anti-flicker check)."""
        if self._is_device_currently_on(device_info):
            return False

        # Check minimum off duration
        last_turned_off = device_info.get("last_turned_off")
        if last_turned_off:
            time_off = (dt_util.now() - last_turned_off).total_seconds()
            min_duration = device_info.get("min_off_duration", DEFAULT_MIN_OFF_DURATION)
            if time_off < min_duration:
                _LOGGER.debug(
                    "Device %s cannot be restored yet (off for %ss, min: %ss)",
                    device_id, round(time_off), min_duration,
                )
                return False

        return True

    def _get_devices_for_shedding(self) -> List[Tuple[str, Dict[str, Any]]]:
        """Get available devices for shedding, sorted by priority."""
        available_devices = []

        for device_id, device_info in self._devices.items():
            # (#780) Capability AND permission — "off" mode (#49) and the
            # user's hands-off opt-out (#650) both live in may_actuate now.
            if not may_actuate(device_info):
                continue
            # Devices another engine peak-manages (#461-peak EV, #649
            # surplus-mode loads) are never shed from here — see
            # _peak_managed_elsewhere for the full rationale.
            if self._peak_managed_elsewhere(device_info):
                continue
            if (not device_info.get("is_critical", False) and
                device_id not in self._devices_shed and
                device_info.get("is_available", False) and
                self._can_shed_device(device_id, device_info)):
                available_devices.append((device_id, device_info))

        # Sort by priority (highest priority number = first to shed)
        available_devices.sort(
            key=lambda x: x[1].get("priority", 5),
            reverse=True
        )

        return available_devices

    def _is_device_currently_on(self, device_info: Dict[str, Any]) -> bool:
        """Check if device is currently turned on."""
        device_state = self._device_discovery.get_device_current_state(device_info)
        return cast(bool, device_state["is_on"])

    def _withheld(self, device_id: str, what: str, target: Any,
                  data: Optional[dict[str, Any]] = None) -> bool:
        """(#1335) The withhold half of the seam: observer mode sends nothing
        — and says what it held back, as ``ControllableDevice.send`` does.
        A peak shed still reaches a load another party steers
        (``external_yield``), as it always did: the fuse comes first."""
        info = self._devices.get(device_id) or {}
        if not self._observer_mode:
            return False
        why = "observer"
        self.withheld_commands.append(
            {"device_id": device_id, "service": what,
             "data": dict(data or {}) or {"entity_id": target}, "why": why})
        del self.withheld_commands[:-20]
        log_on_change(
            _LOGGER, f"lm:withheld:{device_id}:{what}", logging.INFO,
            "%s · load manager WOULD send %s to %s",
            why.upper(), what, info.get("friendly_name", device_id))
        return True

    def _charger_fenced(self, device_id: str, domain: str, service: str,
                        data: dict[str, Any]) -> bool:
        """(#1381 S7, 2.3.0 review) True when this write names a charger's own
        entity or service. THE one fence: ``_send`` and the legacy switch path
        both ask it before anything goes out, so no load row reaches a charger.
        Logs once per device."""
        # (#1460) every entity the call names — a list too, not one string
        hit = charger_fenced_targets(
            self._charger_claimed_entities(), domain, service, data)
        if hit:
            log_on_change(
                _LOGGER, f"lm:charger-write:{device_id}", logging.WARNING,
                "Load management will not write %s.%s to %s: a charger owns "
                "it (#1381)", domain, service, ", ".join(hit))
            return True
        return False

    async def _legacy_switch(self, device_id: str, device_info: dict[str, Any],
                             verb: str) -> bool:
        """(2.3.0 review, #1460) Shed or restore a legacy row (no ``control``
        dict) by its switch. It goes out through ``_send``, the one seam:
        the security rule, the observer withhold and the charger fence. Before
        #1460 this path called discovery's own service call and skipped the
        security rule. True = it went out."""
        entity = str(device_info.get("switch_entity") or "")
        if "." not in entity:
            _LOGGER.warning("Cannot %s %s: no switch entity configured",
                            verb.replace("_", " "), device_id)
            return False
        try:
            return await self._send(
                device_id, entity.split(".", 1)[0], verb, {"entity_id": entity})
        except Exception as err:  # noqa: BLE001 — a failed switch is not a crash
            _LOGGER.error("Failed to %s %s: %s", verb.replace("_", " "),
                          entity, err)
            return False

    async def _send(self, device_id: str, domain: str, service: str,
                    data: dict[str, Any], answer_s: Optional[float] = None) -> bool:
        """(#1335) THE one place the load manager writes to a load (peak-only
        and unregistered loads; surplus loads are the load engine's, #649).
        Observer mode withholds the write here, for every caller —
        the peak shed, the phase guard, a restore. True = it went out.
        (#1362) ``answer_s``: wait that long for the answer and no longer;
        the write itself goes on (``utils.answered_call``)."""
        # (#1443) A security device is never a load: a camera, an alarm panel,
        # a siren or a lock answers to nobody here — judged on the service
        # domain and on every entity the call names, by the one rule the
        # shed ledger's restore asks too (#1460). The charger fence comes
        # after the observer withhold, below, so a dry run still shows it.
        if load_write_refusal(self.hass, domain, service, data, ()) == "security":
            log_on_change(
                _LOGGER, f"lm:security-write:{device_id}", logging.WARNING,
                "Load management will not write %s.%s: a security device is "
                "never a load (#1443)", domain, service)
            return False
        if self._withheld(device_id, f"{domain}.{service}", None, data):
            return False
        # (#1381, charger owner S7) A charger is written by the charger
        # owner only. A row that names a charger's own entity (an old
        # discovered plug on the charger's stop switch, #748) or a charger's
        # service is refused here, whichever caller got this far.
        if self._charger_fenced(device_id, domain, service, data):
            return False
        if answer_s is not None:
            # (#1362) the restore: a bounded wait that does not cancel
            from ..utils.answered_call import async_call_answered
            await async_call_answered(self.hass, domain, service, dict(data),
                                      timeout_s=answer_s)
            return True
        # OBSERVER-GATED: ``_withheld`` above returned for observer mode —
        # this is the seam, the same shape as ``send()``.
        await self.hass.services.async_call(domain, service, dict(data), blocking=True)
        return True

    async def _shed_device(self, device_id: str, reason: str) -> bool:
        """Turn off a device for load shedding. True when the switch was thrown.

        Uses the 'control' config from device discovery to determine how to shed:
        - switch: Turn off the switch entity
        - current: Set number entity to 0A (EV chargers)
        - service: Call service with shed_value (e.g., keba.set_current)
        - input_boolean: Turn off the input_boolean

        (#896) The inter-shed delay is PROGRESSIVE's: one switch, then let
        the meter answer. EMERGENCY is bounded by the plan's need instead —
        several switches in one pass when the need says so.
        """
        if device_id not in self._devices:
            return False

        # Single-writer guard (#461-peak EV, #649 surplus): the side-channel
        # write would fight the owning engine's heartbeat. Belt-and-braces with
        # the two selection-path skips, for any future caller that reaches here.
        if self._peak_managed_elsewhere(self._devices[device_id]):
            _LOGGER.debug(
                "Skipping load-manager shed of %s — peak-managed by another "
                "writer (#461-peak / #649)", device_id,
            )
            return False

        device_info = self._devices[device_id]

        # (#896) "Never switch off" holds on EVERY path that reaches a
        # write — normal, emergency, futility, phase — not just the pickers.
        if device_info.get("is_critical", False):
            _LOGGER.debug("Not shedding %s: marked never switch off", device_id)
            return False

        # (#1443) The user's opt-in holds on EVERY path that reaches a write,
        # not only in the pickers: a mode changed between the plan and the
        # write (or a caller that skipped the picker) is read again here.
        if not may_actuate(device_info):
            _LOGGER.debug("Not shedding %s: SEM control is not turned on for it", device_id)
            return False

        # Check anti-flicker constraint
        if not self._can_shed_device(device_id, device_info):
            _LOGGER.debug("Cannot shed %s: anti-flicker protection active", device_id)
            return False

        # Check if enough time has passed since last shedding
        # (#1048) A phase over its limit is a fuse, not a tariff: like an
        # emergency, its sheds are bounded by the excess, not by a timer.
        if (reason not in ("EMERGENCY", "PHASE") and self._last_shedding_time and
            dt_util.now() - self._last_shedding_time < timedelta(seconds=DEFAULT_LOAD_SHEDDING_DELAY)):
            _LOGGER.debug("Cannot shed %s: shedding delay active", device_id)
            return False

        # RACE CONDITION FIX: Update shedding time BEFORE executing action
        # This prevents multiple concurrent calls from passing the time check
        self._last_shedding_time = dt_util.now()

        # Get control config (new style) or fall back to legacy style
        control = device_info.get("control")
        success = False
        rec = None
        failed = False

        self._shedding_now.add(device_id)
        try:
            # (#896) On disk BEFORE the write: a crash between the write and
            # the next line must still find this load off in the ledger.
            rec = None if self._observer_mode else self._ledger_probe(device_info)
            if rec is not None:
                await self._ledger.async_remember(device_id, rec)
            if control:
                # New unified control config from discover_control_for_energy_device().
                # (#880) Resolved against the ENTITY, not taken on the dict's
                # word — see ``resolved_control_type``.
                control_type = resolved_control_type(control)

                if control_type == "setpoint":
                    entity = control.get("entity")
                    if entity:
                        # Remember what it was set to, so restore puts back
                        # the user's own number rather than a guess.
                        state = self.hass.states.get(entity)
                        floor = setpoint_floor(getattr(state, "attributes", None))
                        previous = None
                        if state is not None:
                            try:
                                previous = finite_float(state.state)
                            except (ValueError, TypeError):
                                previous = None
                        self._devices[device_id]["_pre_shed_setpoint"] = previous

                        success = await self._send(
                            device_id, setpoint_domain(entity), "set_value",
                            {"entity_id": entity, "value": floor})
                        _LOGGER.debug(
                            "Shed device via setpoint %s (%s W -> %s W)",
                            entity, previous, floor,
                        )

                elif control_type == "switch":
                    entity = control.get("entity")
                    if entity:
                        # Record pre-shed state so restore only turns on if it was on
                        switch_state = self.hass.states.get(entity)
                        was_on = switch_state is not None and switch_state.state.lower() in ("on", "true", "1")
                        self._devices[device_id]["_pre_shed_was_on"] = was_on

                        success = await self._send(
                            device_id, "switch", "turn_off",
                            {"entity_id": entity})
                        _LOGGER.debug("Shed device via switch %s (was_on=%s)", entity, was_on)

                elif control_type == "current":
                    entity = control.get("entity")
                    if entity:
                        # Store current value for restore
                        current_state = self.hass.states.get(entity)
                        if current_state:
                            try:
                                self._devices[device_id]["_pre_shed_current"] = finite_float(current_state.state)
                            except (ValueError, TypeError):
                                self._devices[device_id]["_pre_shed_current"] = control.get("original_value", 16)

                        success = await self._send(
                            device_id, "number", "set_value",
                            {"entity_id": entity, "value": 0})
                        _LOGGER.debug("Shed device via current control %s (set to 0A)", entity)

                elif control_type == "service":
                    service = control.get("service")
                    param = control.get("param", "current")
                    shed_value = control.get("shed_value", 0)

                    if service:
                        parts = service.split(".", 1)
                        if len(parts) == 2:
                            domain, svc = parts
                            success = await self._send(
                                device_id, domain, svc,
                                {param: shed_value})
                            _LOGGER.debug("Shed device via service %s", service)

                elif control_type == "input_boolean":
                    entity = control.get("entity")
                    if entity:
                        # Record pre-shed state so restore only turns on if it was on
                        bool_state = self.hass.states.get(entity)
                        was_on = bool_state is not None and bool_state.state.lower() in ("on", "true", "1")
                        self._devices[device_id]["_pre_shed_was_on"] = was_on

                        success = await self._send(
                            device_id, "input_boolean", "turn_off",
                            {"entity_id": entity})
                        _LOGGER.debug("Shed device via input_boolean %s (was_on=%s)", entity, was_on)

            else:
                # Legacy fallback: use switch_entity directly or control_type
                if device_info.get("control_type") == "start_stop":
                    # (#1148) A start/stop-only charger has no current to
                    # write, and its start/stop is decide()'s (#461-peak) —
                    # never thrown from here, even past the guard above.
                    _LOGGER.debug(
                        "Not shedding %s: start/stop-only charger row (#1148)",
                        device_id,
                    )
                    success = False
                elif device_info.get("control_type") == "current":
                    current_entity = device_info.get("switch_entity")
                    charger_service = device_info.get("charger_service")

                    if current_entity and self.hass.states.get(current_entity):
                        success = await self._send(
                            device_id, "number", "set_value",
                            {"entity_id": current_entity, "value": 0})
                    elif charger_service:
                        parts = charger_service.split(".", 1)
                        if len(parts) == 2:
                            domain, service = parts
                            success = await self._send(
                                device_id, domain, service,
                                {"current": 0})
                else:
                    # Record pre-shed state for legacy switch devices
                    switch_entity = device_info.get("switch_entity")
                    if switch_entity:
                        switch_state = self.hass.states.get(switch_entity)
                        was_on = switch_state is not None and switch_state.state.lower() in ("on", "true", "1")
                        self._devices[device_id]["_pre_shed_was_on"] = was_on

                    success = await self._legacy_switch(
                        device_id, device_info, "turn_off")

            if success:
                self._log_shed(device_id, reason, shed=True)
                self._devices_shed.append(device_id)
                self._devices[device_id]["last_turned_off"] = dt_util.now()
                self._devices[device_id]["shed_reason"] = reason
                self._devices[device_id].pop("_ran_since_shed", None)
                # (#1381) what switching it off freed, for _shed_draw_w
                try:
                    _st = self._device_discovery.get_device_current_state(device_info)
                    self._devices[device_id]["shed_draw_w"] = float(
                        _st.get("current_power") or 0.0)
                except Exception:  # noqa: BLE001 — a reading is a nicety here
                    pass
                _LOGGER.info(
                    "Shed device %s (%s load shedding)",
                    device_info.get('friendly_name', device_id), reason,
                )

        except Exception as e:
            failed = True   # the write may have landed: keep the record
            _LOGGER.error("Failed to shed device %s: %s", device_id, e)
        finally:
            self._shedding_now.discard(device_id)
        if rec is not None and not success and not failed:
            await self._ledger.async_drop(device_id)   # nothing was switched
        return success

    def _log_shed(self, device_id: str, reason: str, *, shed: bool,
                  observer: bool = False) -> None:
        """(#1084) A shed or restore that left for the load, to the decision
        log. Recording only; never raises."""
        try:
            from ..coordinator import reason_codes as RC
            from ..coordinator.decision_log import record_shed
            info = self._devices.get(device_id) or {}
            code = (RC.LOAD_PEAK_RESTORE if not shed
                    else RC.LOAD_PHASE_SHED if reason == "PHASE"
                    else RC.LOAD_PEAK_SHED)
            text = ("peak cleared" if not shed
                    else "phase over its limit" if reason == "PHASE"
                    else f"grid peak limit ({str(reason).lower()})")
            record_shed(self.decision_log, device_id,
                        name=str(info.get("friendly_name") or device_id),
                        shed=shed, reason_code=code, text=text,
                        observer=observer)
        except Exception:  # noqa: BLE001 — the log never costs a shed
            _LOGGER.debug("decision log: shed record failed", exc_info=True)

    async def _restore_device(self, device_id: str) -> None:
        """Restore a device that was shed.

        Uses the 'control' config from device discovery to determine how to restore:
        - switch: Turn on the switch entity
        - current: Restore to pre-shed value or let automation handle
        - service: Call service with restore_value
        - input_boolean: Turn on the input_boolean
        """
        if device_id not in self._devices or device_id not in self._devices_shed:
            return

        device_info = self._devices[device_id]

        # Single-writer guard (#461-peak EV, #649 surplus): never restore a
        # device another engine owns — we don't shed them, so they shouldn't be
        # in _devices_shed, but an entry can survive an upgrade or a mode change
        # made while the device was already shed. Drop it WITHOUT turning the
        # load on: the owning engine restarts it on its own criteria (for a
        # surplus load, when there is actually surplus). Turning it on here is
        # exactly the #649 all-night-on-grid failure.
        if self._peak_managed_elsewhere(device_info):
            self._devices_shed = [d for d in self._devices_shed if d != device_id]
            await self._ledger.async_drop(device_id)
            return

        # (arch audit 3A) SEM control was turned off for this load while it
        # was shed: Off means off — SEM writes nothing more, not even the
        # restore. The same one opt-in check every write path asks.
        if not may_actuate(device_info):
            self._devices_shed = [d for d in self._devices_shed if d != device_id]
            await self._ledger.async_drop(device_id)
            _LOGGER.info("Not restoring %s: SEM control is off for it now",
                         device_info.get("friendly_name", device_id))
            return

        # Check anti-flicker constraint
        if not self._can_restore_device(device_id, device_info):
            return

        # Get control config (new style) or fall back to legacy style
        control = device_info.get("control")
        success = False

        try:
            if control:
                # New unified control config — resolved against the entity (#880).
                control_type = resolved_control_type(control)

                if control_type == "setpoint":
                    entity = control.get("entity")
                    previous = device_info.get("_pre_shed_setpoint")
                    if entity and previous is not None:
                        success = await self._send(
                            device_id, setpoint_domain(entity), "set_value",
                            {"entity_id": entity, "value": float(previous)})
                        _LOGGER.debug("Restored setpoint %s to %s W", entity, previous)
                    elif entity:
                        # Never read a pre-shed value (shed before an upgrade,
                        # or the entity was unreadable). Writing a guessed
                        # wattage is worse than leaving the floor in place and
                        # letting whoever owns the load set it — a surplus
                        # device gets its next allocation on the next cycle.
                        success = True
                        _LOGGER.info(
                            "Restoring %s without a pre-shed setpoint — left at "
                            "its floor for its owner to set", entity,
                        )

                elif control_type == "switch":
                    entity = control.get("entity")
                    if entity:
                        # Check if device was on before shedding
                        # If unknown (e.g. after restart), check current state
                        was_on = device_info.get("_pre_shed_was_on")
                        if was_on is None:
                            current = self.hass.states.get(entity)
                            was_on = current is not None and current.state.lower() in ("on", "true", "1")
                        if not was_on:
                            # Device was OFF before shedding — don't turn it back on
                            success = True
                            _LOGGER.info("Skipping restore of %s — was off before shedding", entity)
                        else:
                            success = await self._send(
                                device_id, "switch", "turn_on",
                                {"entity_id": entity})
                            _LOGGER.debug("Restored device via switch %s", entity)

                elif control_type == "current":
                    # For current-control devices (EV chargers), we have options:
                    # 1. Restore to pre-shed value (if stored)
                    # 2. Let automation handle it (for EV chargers with peak-aware charging)
                    # For now, just mark as restored and let automation handle
                    success = True
                    _LOGGER.debug(
                        f"Restored current-control device {device_id} "
                        f"(automation will resume with appropriate current)"
                    )

                elif control_type == "service":
                    service = control.get("service")
                    param = control.get("param", "current")
                    restore_value = control.get("restore_value", 16)

                    if service:
                        parts = service.split(".", 1)
                        if len(parts) == 2:
                            domain, svc = parts
                            success = await self._send(
                                device_id, domain, svc,
                                {param: restore_value})
                            _LOGGER.debug("Restored device via service %s", service)

                elif control_type == "input_boolean":
                    entity = control.get("entity")
                    if entity:
                        was_on = device_info.get("_pre_shed_was_on")
                        if was_on is None:
                            current = self.hass.states.get(entity)
                            was_on = current is not None and current.state.lower() in ("on", "true", "1")
                        if not was_on:
                            success = True
                            _LOGGER.info("Skipping restore of %s — was off before shedding", entity)
                        else:
                            success = await self._send(
                                device_id, "input_boolean", "turn_on",
                                {"entity_id": entity})
                            _LOGGER.debug("Restored device via input_boolean %s", entity)

            else:
                # Legacy fallback
                if device_info.get("control_type") in ("current", "start_stop"):
                    # For EV charger, just mark as restored (#1148: a
                    # start/stop-only one too — nothing is written)
                    success = True
                else:
                    was_on = device_info.get("_pre_shed_was_on")
                    if was_on is None:
                        # Unknown pre-shed state — check current device state
                        switch_entity = device_info.get("control", {}).get("entity") or device_info.get("entity_id")
                        if switch_entity:
                            current = self.hass.states.get(switch_entity)
                            was_on = current is not None and current.state.lower() in ("on", "true", "1")
                        else:
                            was_on = False
                    if not was_on:
                        success = True
                        _LOGGER.info(
                            "Skipping restore of %s — was off before shedding",
                            device_info.get("friendly_name", device_id)
                        )
                    else:
                        success = await self._legacy_switch(
                            device_id, device_info, "turn_on")

            if success:
                self._log_shed(device_id, "RESTORE", shed=False)
                self._devices_shed.remove(device_id)
                await self._ledger.async_drop(device_id)
                self._last_restore_time = dt_util.now()
                self._devices[device_id]["last_turned_on"] = dt_util.now()
                self._devices[device_id].pop("shed_reason", None)
                self._devices[device_id].pop("shed_phase", None)
                self._devices[device_id].pop("_ran_since_shed", None)
                self._phase_shed_ids.pop(device_id, None)
                _LOGGER.info("Restored device %s", device_info.get('friendly_name', device_id))
                if not self._devices_shed:
                    self._end_shed_episode()
                if not self._phase_episode_open():
                    self._end_phase_episode()

        except Exception as e:
            _LOGGER.error("Failed to restore device %s: %s", device_id, e)

    def get_load_management_data(self) -> Dict[str, Any]:
        """Get current load management data for sensors."""
        total_devices = len(self._devices)
        held = self._held_shed_ids()
        # "Switchable" = controllable AND currently on (i.e. could be shed now).
        # Previously counted all available+controllable devices, which kept the
        # number at "10" even when the user had turned them all off (#193).
        # Devices another engine peak-manages are excluded everywhere
        # (#461-peak EV, #649 surplus loads): load_management neither sheds them
        # nor counts them as sheddable, so the sensor doesn't over-report — "how
        # much can we shed?" must match what shedding will actually target (a
        # 22 kW EV draw, or a surplus pump the surplus controller owns, is NOT
        # reducible from here).
        # (#780) ...and the mode: a load the user set to Off is not sheddable,
        # so counting it here over-reported "how much can we shed?" in exactly
        # the way the paragraph above says it must not. may_actuate asks both
        # axes, which is what _get_devices_for_shedding walks.
        controllable_devices = sum(
            1 for d in self._devices.values()
            if not self._peak_managed_elsewhere(d)
            and may_actuate(d)
            and d.get("is_available", False)
            and self._is_device_currently_on(d)
        )

        available_reduction = sum(
            self._device_discovery.get_device_current_state(device_info)["current_power"] / 1000
            for device_id, device_info in self._devices.items()
            if (not self._peak_managed_elsewhere(device_info) and
                may_actuate(device_info) and
                not device_info.get("is_critical", False) and
                device_id not in self._devices_shed and
                self._is_device_currently_on(device_info))
        )

        warning_level, emergency_level = self._effective_levels()

        return {
            "state": self._state,
            "target_peak_limit": self._target_peak_limit,
            # (#717, found in review) repaired at read time, not the raw
            # stored values — a consumer of this dict must see the same
            # ladder _monitor_and_shed() actually shed against, not a stored
            # ladder that could still be inverted (set_option writes with no
            # validation; pre-#717 entries could predate the options-flow
            # ordering check).
            "warning_level": warning_level,
            "emergency_level": emergency_level,
            # (#716) The label, not the number. The stored kW values stay as
            # they are and keep flowing to the sensors — no consumer of this
            # dict ever sees an infinity, so nothing downstream can render
            # NaN. Cards read this flag to show "Unlimited" instead.
            "peak_limit_unlimited": self._peak_unlimited,
            "total_devices": total_devices,
            "controllable_devices": controllable_devices,
            # (#1419) what SEM holds off — not a load handed back by hand
            "devices_shed": len(held),
            "devices_shed_list": held,
            "available_load_reduction": round(available_reduction, 2),
            "enabled": self._enabled,
            "devices": {
                did: {**dinfo, "is_shed": did in held
                      or did in self._phase_held, **self._phase_overlay(did)}
                for did, dinfo in self._devices.items()
            },
            # (#1048) the phase guard's shed path: this cycle's verdict and
            # the surplus-owned loads held for a phase
            "phase_shed_path": self._phase_shed_path,
            "phase_held": dict(self._phase_held),
            "consecutive_peak_15min": self._consecutive_peak_15min,
            "monthly_consecutive_peak": self._monthly_consecutive_peak,
            # (#1438) the month that peak belongs to, published with it
            "monthly_peak_start": self._monthly_peak_start.isoformat(),
            # #433 — telemetry surface (mirrors classifier_path /
            # dampening_path pattern). Last-call decision paths so
            # users hitting an unexpected state can self-diagnose.
            "state_decision_path": self._last_state_decision_path,
            "process_path": self._last_process_path,
            "action_path": self._last_action_path,
            "last_error": self._last_error_message,
            # (#896) The plan's verdict and its numbers: what the meter asked
            # for, what SEM could answer with, and whether the peak was ours
            # to fix at all.
            "shed_path": self._shed_path,
            "shed_need_w": round(self._shed_need_w),
            "shed_sheddable_w": round(self._shed_sheddable_w),
            "shed_futile": self._shed_futile,
            "uncontrolled_w": round(self._uncontrolled_w),
        }

    def get_peak_margin(self, current_peak: float) -> float:
        """Get remaining margin before target peak is reached."""
        return max(0, self._active_target_kw() - current_peak)