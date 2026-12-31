"""Unified Device Registry for SEM Solar Energy Management.

Single source of truth for all controllable devices. Reads devices from the
HA Energy Dashboard's "Individual devices" list, auto-discovers control
entities, and syncs to both SurplusController and LoadManagementCoordinator.

Flow:
    HA Energy Dashboard (.storage/energy)
        → device_consumption[] (flat list)
            ↓
    UnifiedDeviceRegistry
        → auto-discover control entity per device (3-strategy logic)
        → load manual mappings from .storage/sem_device_mappings
        → position in list = priority (overridable via drag-and-drop)
            ↓
        ├── SurplusController.register_device(ControllableDevice)
        ├── LoadManagement._devices[id] = dict
        └── sensor.sem_controllable_devices_count attributes (card reads this)
"""
from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional, TYPE_CHECKING, cast
from collections.abc import Collection

from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store

from ..ha_energy_reader import (
    read_energy_dashboard_config,
    get_all_individual_devices,
    _find_load_power_sensor,
)
from .load_device_discovery import (
    LoadDeviceDiscovery, is_security_control, is_security_entity, resolve_load_is_on,
    security_role_of,
)
from .load_management import is_charger_load_row
# (#780/#888) the two axes, asked of the module that owns them. Imported
# unaliased so a structural test can see the call.
from .device_axes import user_hands_off
from .host_guard import area_name_of, looks_like_host
from ..devices.base import (
    BandedCurrentLoad,
    CLIMATE_HVAC_MODES,
    SwitchDevice,
    surplus_device_from_spec,
)
from ..devices.power_setpoint import (   # (#880) ONE producer, over there
    PowerSetpointDevice, device_class_for_control,
)
from ..devices.base import _MAX_PLAUSIBLE_LOAD_W
from ..devices.held_power import held_power_from_states
from ..consts.core import RATED_POWER_RULE, RATED_POWER_START_PEAK_RATIO
from ..hardware_detection import discover_ev_charger_from_registry, find_heater_thermometer
from ..const import DOMAIN
from ..const import LOAD_PRIORITY_BASE as _LOAD_PRIORITY_BASE
from ..consts.devices import load_phase
from ..coordinator.units import finite_float

if TYPE_CHECKING:
    from ..coordinator.surplus_controller import SurplusController
    from ..devices.base import ControllableDevice
    from ..devices.tank_goal import TankGoal

#: (#880) Domains whose control is a watt SETPOINT rather than a contact.
#: The reporter configured "Control type: Number entity" and got a
#: SwitchDevice, so SEM turned the AC-THOR fully on and wrote no value.
_LOGGER = logging.getLogger(__name__)

#: Seconds the delayed re-discovery waits after start, so other
#: integrations' entities exist by then.
REDISCOVERY_DELAY_S = 35

STORAGE_VERSION = 1
STORAGE_KEY = "sem_device_mappings"
#: (#1253) a copy of the two keys older builds drop when they rewrite the
#: device file; a file of its own, which they never touch
STORAGE_COPY_KEY = f"{DOMAIN}_device_marks"


#: (#880) The top of every EVSE SEM supports. A "current" control that
#: ranges past it is not amperes — see ``_register_current_control``.
MAX_PLAUSIBLE_CHARGER_AMPS: int = 32


#: (#1341) The longest name a user may give a load.
LOAD_NAME_MAX = 60


def clean_load_name(value: Any) -> str:
    """(#1341) A load name as typed, made safe to store and show: one line
    of plain text, trimmed, at most ``LOAD_NAME_MAX`` characters. Empty
    means "no own name" — the automatic one applies."""
    if value is None:
        return ""
    text = "".join(ch if ch.isprintable() else " " for ch in str(value))
    return " ".join(text.split())[:LOAD_NAME_MAX].strip()


def _tariff_payload(live: Any, goals: Dict[str, Any]) -> Dict[str, Any]:
    """(#812) The own-tariff fields for the card: the live device's, else
    what is stored (no live object yet)."""
    from ..coordinator.device_tariff import parse_rate, tariff_of
    if live is not None:
        t = tariff_of(live)
        return {"tariff_rate": t.rate, "tariff_entity": t.entity,
                "tariff_meter": t.meter}
    return {"tariff_rate": parse_rate(goals.get("tariff_rate")),
            "tariff_entity": str(goals.get("tariff_entity") or ""),
            "tariff_meter": str(goals.get("tariff_meter") or "")}


def _goal_bool(value: Any) -> bool:
    """(#620) Parse a stored goal bool. The service persists these as STRINGS
    ("True"/"False"), and ``bool("False")`` is True in Python — so an explicit
    truthiness test is required, never bool(). Accepts native bools too."""
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in ("true", "1", "on", "yes")


@dataclass
class UnifiedDevice:
    """A device from the Energy Dashboard with discovered/mapped control."""

    energy_sensor: str
    power_sensor: Optional[str]
    name: str
    priority: int
    is_ev: bool = False
    control: Optional[Dict[str, Any]] = None
    is_critical: bool = False
    # (#896) its name or area says it powers the network / HA host
    host_guard: bool = False
    has_manual_mapping: bool = False
    # (#650) "hands off this device" — the user's explicit opt-out, applied from
    # the registry's ``_controllable_overrides`` at build. Only ever RESTRICTS:
    # ``True`` can't invent controllability on a device with no control config
    # (LoadManagement would count it as sheddable and then have nothing to
    # switch), so re-enabling clears the override back to the derived value.
    controllable_override: Optional[bool] = None

    @property
    def device_id(self) -> str:
        """Derive stable ID from energy sensor."""
        if "." in self.energy_sensor:
            name = self.energy_sensor.split(".", 1)[1]
        else:
            name = self.energy_sensor
        for suffix in ["_energy", "_total_energy", "_consumption", "_power"]:
            if name.endswith(suffix):
                name = name[: -len(suffix)]
                break
        return f"energy_dashboard_{name}"

    @property
    def has_control_handle(self) -> bool:
        """CAPABILITY (#780): a way to control this appliance was found.

        Pure discovery fact — the user's "hands off" opt-out doesn't reach in
        here. Before #780 it did, so a load the user had told SEM never to
        touch reported as if no control had ever been discovered for it, and
        any consumer asking "can this even be controlled?" got the user's
        preference back instead. See ``features/device_axes.py``.
        """
        return self.control is not None

    @property
    def user_hands_off(self) -> bool:
        """PERMISSION (#650/#780): the user's explicit "never touch this load".

        ``True`` is not the symmetric case and therefore not an opt-out either
        — it clears the override back to the derived value rather than
        inventing controllability. See the field's docstring.
        """
        return self.controllable_override is False

    @property
    def is_controllable(self) -> bool:
        """DEPRECATED (#780) — the two axes mixed, under a name that reads as
        only one of them. Kept for one release so outward readers that predate
        the split keep answering; ask ``has_control_handle`` /
        ``user_hands_off`` instead.
        """
        return self.has_control_handle and not self.user_hands_off

    @property
    def control_entity(self) -> Optional[str]:
        """Extract entity from control dict."""
        if not self.control:
            return None
        return self.control.get("entity") or self.control.get("service")

    def to_dict(self) -> Dict[str, Any]:
        """Serialize for sensor attributes / card consumption."""
        return {
            "name": self.name,
            "priority": self.priority,
            # (#780) both axes, then the mixed legacy key derived from them.
            "has_control_handle": self.has_control_handle,
            "user_hands_off": self.user_hands_off,
            "is_controllable": self.is_controllable,
            "is_critical": self.is_critical,
            "host_guard": self.host_guard,
            "power_entity": self.power_sensor,
            "energy_sensor": self.energy_sensor,
            "control": self.control,
            "control_entity": self.control_entity,
            "is_ev": self.is_ev,
            "has_manual_mapping": self.has_manual_mapping,
            "device_id": self.device_id,
        }


# (#805) What a device SEM discovered BY ITSELF may do before the user has
# said anything: nothing but be watched. It used to be "peak_only", which
# load management may shed — so a fresh install could switch hardware the
# user never configured. #803: a wallbox visible in the Energy Dashboard was
# discovered as a generic load, shed for peak, and the reporter uninstalled
# to get his car charging. Discovery is a suggestion, not consent.
DEFAULT_DISCOVERED_CONTROL_MODE = "off"

# What that default used to be. The upgrade freezes every device it already
# knows at this value, so an existing install's behaviour does not change.
LEGACY_DISCOVERED_CONTROL_MODE = "peak_only"


def _freeze_known_control_modes(
    overrides: Dict[str, str], known_ids: List[str],
) -> List[str]:
    """Pin already-known devices at the OLD default before it changes (#805).

    Flipping a default silently rewrites every install that never made an
    explicit choice — their peak shedding would just stop, with no event to
    explain it. So on upgrade each device already in the roster gets an
    explicit ``peak_only`` entry: the same behaviour, now written down.
    Devices discovered afterwards get the new monitor-only default.

    Idempotent by construction: it only ever fills a MISSING key, so a user
    who later sets a device to ``off`` is not re-frozen on the next boot.
    Returns the device_ids it froze.
    """
    frozen = []
    for did in known_ids:
        if did and did not in overrides:
            overrides[did] = LEGACY_DISCOVERED_CONTROL_MODE
            frozen.append(did)
    return frozen


def _control_record_ids(data: Dict[str, Any], shed_ids: Collection[Any] = (), *,
                        is_security: Callable[[Any], bool] = lambda control: False) -> List[str]:
    """(#1443) The devices this install has actually CONTROLLED before — the
    only ones the #805 upgrade pin may keep at ``peak_only``.

    A record of control is a manual control mapping, a controllable or
    critical choice, or a record in the shed ledger. A priority, a goal, a
    rated power or a dependency says nothing about control: reading them
    pinned a device the user never opted in (it only needed a place on the
    dashboard card). A mapping that reaches a security device never pins.
    """
    ids: List[str] = []
    mappings = data.get("mappings")
    if isinstance(mappings, dict):
        for key, control in mappings.items():
            if isinstance(control, dict) and not is_security(control):
                ids.append(key)
    for name in ("controllable_overrides", "critical_overrides"):
        block = data.get(name)
        if isinstance(block, dict):
            ids.extend(block)
    ids.extend(str(d) for d in (shed_ids or ()))
    return ids


def _migrate_control_modes(overrides: Dict[str, str]) -> List[str]:
    """Map the removed 'surplus_target' control mode to 'surplus' in place (#235).

    Returns the list of device_ids that were migrated.
    """
    migrated = [did for did, mode in overrides.items() if mode == "surplus_target"]
    for did in migrated:
        overrides[did] = "surplus"
    return migrated


class UnifiedDeviceRegistry:
    """Reads Energy Dashboard devices, discovers controls, syncs to both systems."""

    def __init__(
        self,
        hass: HomeAssistant,
        surplus_controller: SurplusController,
        load_manager: Any,
        discovery: LoadDeviceDiscovery,
    ) -> None:
        self.hass = hass
        self._surplus_controller = surplus_controller
        self._load_manager = load_manager
        self._discovery = discovery
        self._store: Store[dict[str, Any]]
        self._store = Store(hass, STORAGE_VERSION, STORAGE_KEY)
        self._copy_store: Store[dict[str, Any]]
        self._copy_store = Store(hass, STORAGE_VERSION, STORAGE_COPY_KEY)
        self._devices: List[UnifiedDevice] = []
        self._manual_mappings: Dict[str, Dict[str, Any]] = {}
        self._priority_overrides: Dict[str, int] = {}
        self._control_mode_overrides: Dict[str, str] = {}  # device_id → "off"/"peak_only"/"surplus"
        # (#1119) ids whose mode the USER picked. The #805 freeze writes
        # "peak_only" into the same map for every known id, so a stored
        # peak_only alone does not say the user chose it.
        self._user_control_modes: set[str] = set()
        # (#122/#576) device_id → [parent_id] "Requires" link. Persisted HERE so
        # a device rebuild (drag → async_refresh_devices, the 35s re-discovery,
        # config change, restart) re-applies it — pre-fix it lived only on the
        # transient live device and got wiped on every re-sync ("separated all
        # the time").
        self._dependency_overrides: Dict[str, list[Any]] = {}
        # (#650) device_id → user's "critical" / "controllable" toggles from the
        # priority card. Persisted HERE, exactly like the dependency and
        # priority overrides above, because ``_sync_to_load_manager``
        # WHOLESALE-REPLACES the LoadManagement entry on every rebuild (drag,
        # the 35 s re-discovery, a config change, restart). Pre-fix these two
        # flags lived only in that dict, so "hands off the pond pump" or "the
        # freezer is critical" silently reverted to the defaults within 35 s and
        # the next peak event shed the device anyway.
        # ``_critical_overrides`` stores BOTH values (False is a meaningful
        # "un-mark it"); ``_controllable_overrides`` stores only False — a True
        # override can't invent controllability, so re-enabling deletes the key.
        self._critical_overrides: Dict[str, bool] = {}
        # (#896) ids "never switch off" by the host/network guard alone (no
        # explicit user flag): the guard's default, which the user may lift
        self._host_guarded: set[str] = set()
        self._controllable_overrides: Dict[str, bool] = {}
        # (#650) the legacy adoption must run EXACTLY ONCE. On any later refresh
        # the LoadManagement dict is the registry's OWN last sync, so re-reading
        # it resurrects a flag the user just cleared: re-enabling "controllable"
        # DELETES the key, and a second adoption pass would immediately put it
        # back from the not-yet-resynced LM entry. That is this very bug, rebuilt.
        self._legacy_flags_adopted: bool = False
        # (#576) device_id → learned rated_power (W). A sensor-equipped load
        # self-calibrates its real draw at runtime (calibrate_rated_power); we
        # PERSIST that here so it survives a restart instead of resetting to the
        # 1 kW default floor, and re-apply it when the device is rebuilt. Seeded
        # once from the power sensor's recorder history so a fresh device shows
        # its real rating immediately rather than the placeholder.
        self._rated_power_overrides: Dict[str, float] = {}
        # (#1067) device_ids whose saved rating was learned under the old
        # rule — the highest single reading, so a motor or compressor start
        # could be it. Each is checked once more against the level its
        # sensor HELD in the recorder's history. Persisted until settled.
        self._ratings_to_recheck: set[str] = set()
        # (#1067) device_id → the saved rating ``_initial_rated_power`` built
        # it with. Only a device built from the saved number may be moved
        # DOWN by its re-check; a rating a device was given (a heat pump's
        # configured power) never is.
        self._built_from_store: Dict[str, float] = {}
        # device_ids we've already tried to seed from history this session — so
        # a device with no history yet isn't re-queried on every 35 s refresh.
        self._rating_seed_attempted: set[str] = set()
        # (#967) The history seed reads the recorder, and the recorder is slow
        # on a long window. Setup does not wait for it: Home Assistant cancels
        # a setup that overruns its start-up budget, and the whole integration
        # then fails to load. Turned on by
        # ``async_seed_ratings_from_history`` once HA has started.
        self._history_seeds_enabled: bool = False
        # (#576) Only surface the home-battery priority row when the install
        # actually has a battery. Set by the coordinator each cycle from
        # ``power.battery_soc is not None``; batteryless systems never see it.
        self._has_battery: bool = False
        # (#576 P2.1) Configured EV chargers, handed over each cycle by the
        # coordinator (mirrors ``_has_battery``). Each is the authoritative
        # source for that charger's priority-list row, keyed by its CONTROL
        # id — so the card row, the drag store, the per-charger loop and
        # the reclaim gate all share ONE identity. The ED ``is_ev`` naming
        # guess is suppressed when chargers are configured (no double-add).
        self._ev_charger_rows: List[Dict[str, Any]] = []
        # (#559 Phase 0) Devices registered via the register_surplus_device
        # service. Pre-fix these lived only in the surplus controller's
        # memory and silently vanished on every restart.
        # device_id → {entity_id, name, priority, rated_power,
        #              power_entity_id, control_mode}
        self._service_registrations: Dict[str, Dict[str, Any]] = {}
        # (#559 Phases 1-3) per-device goal config (targets, deadline,
        # top-up policy, stop condition) — device_id → dict. Applies to
        # BOTH auto-discovered and service-registered devices.
        self._device_goals: Dict[str, Dict[str, Any]] = {}
        # Serialize goal writes: async_update_device_goal is a read-modify-write
        # that snapshots the dict inside _save_storage across await points, so
        # two concurrent updates (the card writes stop_entity + stop_at as two
        # separate calls) could interleave and one stale snapshot would clobber
        # the other — the value would silently drop back to 0 (caught live on
        # the Heizband PROD test). One lock makes each update atomic.
        self._goal_write_lock = asyncio.Lock()
        # (#1341) device_id → the name a load has without the user's own
        self._auto_names: Dict[str, str] = {}
        # (#622) Callback that re-applies persisted per-device accrued daily
        # runtime from the coordinator's storage onto any device that came back
        # EMPTY after a rebuild. Set by the coordinator after construction.
        # Runtime uniquely lives in the coordinator's daily store (not this
        # registry's override store), so unlike rated_power / dependencies /
        # goals it isn't re-applied from _store during _sync_to_surplus_controller;
        # this hook closes that gap for a device that appears only via the 35 s
        # delayed re-discovery, after the one-shot setup restore already ran.
        self._runtime_restore_hook: Optional[Callable[[], None]] = None

    @property
    def devices(self) -> List[UnifiedDevice]:
        """Return current device list."""
        return self._devices

    async def _restore_from_copy(self, data: dict[str, Any]) -> tuple[Any, ...]:
        """(#1253) A device file with no hands-off latch was rewritten by an
        older build, which keeps only the keys it knows. Put the two it
        dropped back from the copy; a mode the older build changed or
        removed is no longer the user's."""
        copy_store = getattr(self, "_copy_store", None)
        try:
            kept = await copy_store.async_load() if copy_store is not None else None
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("(#1253) could not read the marks copy: %s", err)
            kept = None
        if not isinstance(kept, dict) or "legacy_flags_adopted" not in kept:
            return data, False
        kept_users = kept.get("control_modes_user") or []
        if not isinstance(kept_users, list):
            return data, False
        modes = data.get("control_modes") or {}
        users = [d for d in kept_users if isinstance(d, str) and d in modes]
        _LOGGER.info("(#1253) restored the hands-off latch and %d load mode(s) "
                     "an older SEM version dropped", len(users))
        return {**data, "legacy_flags_adopted": bool(kept["legacy_flags_adopted"]),
                "control_modes_user": users}, True

    async def _load_storage(self) -> None:
        """Load the registry's own store and run its one-shot upgrades.

        Split out of ``async_initialize`` (#888) so the store migration is
        a unit that can be exercised without discovery, HA, or a running
        load manager — the two-store round-trip that put the fabricated
        hands-off flag back on .175 was only reproducible once this had
        its own seam.
        """
        try:
            data = await self._store.async_load()
            restored = False
            if data and "legacy_flags_adopted" not in data:
                data, restored = await self._restore_from_copy(data)
            if data:
                self._manual_mappings = data.get("mappings", {})
                self._priority_overrides = data.get("priority_overrides", {})
                self._control_mode_overrides = data.get("control_modes", {})
                self._user_control_modes = set(data.get("control_modes_user", []) or [])
                self._dependency_overrides = data.get("dependencies", {})
                # (#650) tolerate legacy/hand-edited stores: coerce to bool
                self._critical_overrides = {
                    k: bool(v) for k, v in data.get("critical_overrides", {}).items()
                }
                self._controllable_overrides = {
                    k: bool(v) for k, v in data.get("controllable_overrides", {}).items()
                }
                # (#888) ONE-SHOT: drop hands-off flags SEM fabricated about
                # itself. Adoption used to read the DERIVED ``is_controllable``
                # as the user's opt-out, so every Energy-Dashboard device whose
                # switch was not yet discovered at startup was written down as
                # "never touch this" — permanently, and unreachable from any
                # surface, so the Control card answered "SEM won't act"
                # whatever Mode was picked.
                #
                # Clearing them is safe rather than a guess, and the dates say
                # why: this store was created 25.07.2026 (6fdd1eec), while the
                # only UI that could ever write the flag died in the LitElement
                # migration on 14.05.2026 (e36b66fa) — a dead handler survives
                # in the card, but nothing emits to it. No entry written into
                # this store can be a surviving user click.
                #
                # One-shot by marker, not by heuristic: once the axis has an
                # honest writer again a real opt-out must never be swept away
                # by an upgrade.
                #
                # THE MARKER IS THE ADOPTION LATCH, PERSISTED — and that is
                # load-bearing, found live on .175 the first time this ran:
                # the flags were cleared here, and 35 s later adoption put
                # them straight back. The LoadManagement store carries its
                # own copy of ``user_hands_off`` for every row — SEM's derived
                # output from the PREVIOUS run, persisted in a second place —
                # and adoption, latched only in memory, re-read that echo as
                # the user's word on every restart. The fabricated flag
                # round-tripped through two stores; clearing one of them was
                # half a fix.
                #
                # Adoption exists to seed a pre-#650 install ONCE. A registry
                # store at all proves that has happened — the store and the
                # adopter arrived in the same commit — so on any load with
                # data the latch is set and stays set across restarts.
                # ABSENT is not FALSE — the three-state rule, in its own
                # store. A store with NO latch key at all predates #888: its
                # hands-off flags can only be adoption's fabrication, so
                # clear them and latch. A store that HAS the key is post-#888
                # and every flag in it was set through an honest writer —
                # respect the value, and if adoption simply has not run yet
                # (False), leave the flags AND the latch alone. The first
                # version tested ``not data.get(...)`` and so read a fresh
                # install's honest ``False`` as "needs migration", wiping a
                # genuine opt-out on its first restart; #650's own
                # round-trip test caught it in the same minute.
                if "legacy_flags_adopted" not in data:
                    if self._controllable_overrides:
                        _fabricated = sorted(self._controllable_overrides)
                        self._controllable_overrides = {}
                        _LOGGER.warning(
                            "(#888) cleared %d hands-off flag(s) SEM had set "
                            "about itself, not the user: %s — these loads are "
                            "SEM's to act on again, subject to the Mode you "
                            "picked",
                            len(_fabricated), _fabricated[:6],
                        )
                    self._legacy_flags_adopted = True
                    # Persist NOW, before any refresh can run adoption. The
                    # first version set a flag here and saved "later" —
                    # later was after the delayed rediscovery, which is
                    # exactly when adoption fires.
                    await self._save_storage()
                else:
                    self._legacy_flags_adopted = bool(data["legacy_flags_adopted"])
                self._rated_power_overrides = {
                    k: float(v) for k, v in
                    data.get("rated_power_overrides", {}).items()
                    if v is not None
                }
                # (#1067) A store from before the held rule: every saved
                # rating may be one start peak, so each gets checked again.
                try:
                    rule = int(data.get("rated_power_rule") or 0)
                except (TypeError, ValueError):
                    rule = 0
                if rule < RATED_POWER_RULE:
                    self._ratings_to_recheck = set(self._rated_power_overrides)
                else:
                    marks = data.get("rated_power_recheck")
                    self._ratings_to_recheck = {
                        str(d) for d in (marks if isinstance(marks, list) else [])
                        if str(d) in self._rated_power_overrides
                    }
                self._service_registrations = data.get("service_registrations", {})
                self._device_goals = data.get("device_goals", {})
                # Migrate the removed "surplus_target" mode (#235): a device set to
                # surplus_target in v1.5.9 keeps surplus charging (rather than silently
                # falling back to peak_only). The "stop at target" intent is now the
                # separate "Limit surplus to target" switch, which the user can re-enable.
                # (#805) Freeze what this install already knows at the OLD
                # default BEFORE the new monitor-only one applies — an
                # upgrade must not silently stop somebody's peak shedding.
                # Keyed off the persisted roster, so it can only ever pin
                # devices this install has actually seen.
                # Every key in the store that names a device this install
                # has already seen. Verified against a live 19-device store
                # (2026-08-19): 7 devices had an explicit mode and 12 were
                # riding the implicit default — exactly the set that would
                # have silently stopped being shed. There is no
                # "known_devices" roster key; these ARE the roster.
                # (#1443) Only a RECORD OF CONTROL pins: a control mapping, a
                # controllable/critical choice, or a shed-ledger record. A
                # priority, a goal or a rating is no consent to shed.
                _known = _control_record_ids(
                    data, await self._shed_ledger_ids(),
                    is_security=lambda c: is_security_control(
                        self.hass, c, chosen=True))
                _frozen = _freeze_known_control_modes(
                    self._control_mode_overrides, _known)
                if _frozen:
                    _LOGGER.info(
                        "#805 — pinned %d already-known device(s) at "
                        "'%s' so this upgrade changes nothing; devices "
                        "discovered from here on are monitor-only until "
                        "you opt them in: %s",
                        len(_frozen), LEGACY_DISCOVERED_CONTROL_MODE,
                        ", ".join(_frozen[:6]),
                    )
                migrated = _migrate_control_modes(self._control_mode_overrides)
                if migrated:
                    _LOGGER.info(
                        "Migrated %d device(s) from removed 'surplus_target' mode to 'surplus' (#235): %s",
                        len(migrated), ", ".join(migrated),
                    )
                _LOGGER.debug(
                    "Loaded %d manual mappings, %d priority overrides, %d control modes",
                    len(self._manual_mappings),
                    len(self._priority_overrides),
                    len(self._control_mode_overrides),
                )
                if restored:
                    # everything is loaded, so the save writes the whole file
                    await self._save_storage()
        except Exception as e:
            _LOGGER.warning("Could not load device mappings: %s", e)

    async def _shed_ledger_ids(self) -> List[str]:
        """(#1443) The ids in the shed ledger: loads SEM switched off before.
        Never raises — no readable ledger means no records."""
        try:
            from .shed_ledger import LEDGER_KEY
            found = await cast("Store[dict[str, Any]]", Store(self.hass, 1, f"{DOMAIN}_{LEDGER_KEY}")).async_load()
            records = found.get("records") if isinstance(found, dict) else None
            return [str(k) for k in records] if isinstance(records, dict) else []
        except Exception:  # noqa: BLE001
            return []

    async def async_initialize(self) -> None:
        """Load manual mappings from storage, then refresh devices.

        Also schedules a delayed re-discovery after 35s because at startup
        many entities aren't available yet (HA loads integrations in stages).
        """
        await self._load_storage()

        # (#662) Both dependency stores are loaded now — break any cycle a
        # pre-guard or hand-edited store carried in, before a device can
        # deadlock on it. Persist the repair so the warning doesn't fire again
        # on every future restart. Deliberately outside the load try/except:
        # a failure here is a SAVE failure and must not be reported as
        # "could not load device mappings". The repair itself already holds
        # in memory either way, so a failed save only costs us a repeat on the
        # next restart.
        try:
            if self._sanitize_dependency_cycles():
                await self._save_storage()
        except Exception as e:  # pragma: no cover - defensive
            _LOGGER.warning("Could not persist dependency-cycle repair: %s", e)

        await self.async_refresh_devices()

        # (#559 Phase 0) Re-register persisted service devices — pre-fix a
        # restart silently dropped everything the user registered.
        self._register_service_devices()

        # Schedule delayed re-discovery after entities are fully loaded
        async def _delayed_rediscovery() -> None:
            await self._rediscovery_wait()
            _LOGGER.info("Running delayed device re-discovery...")
            await self.async_refresh_devices()

        self.hass.async_create_task(_delayed_rediscovery())

    async def _rediscovery_wait(self) -> None:
        """How long the delayed re-discovery waits for entities to load.

        Its own method so a test can let the wait end when setup is done,
        not 35 real seconds later (#1266).
        """
        await asyncio.sleep(REDISCOVERY_DELAY_S)

    # (#559) goal properties settable via update_device_config / register.
    # Grounded core after the beta.19 freeze: runtime target + top-up policy
    # (solar_only|cheap_hours) + external stop condition. Deleted keys from
    # beta.18 (daily_max_runtime_min, daily_target_energy_kwh, daily_max_energy_kwh,
    # target_deadline) are ignored on load — see _apply_goals.
    GOAL_PROPERTIES = (
        "daily_min_runtime_min", "top_up_policy",
        "stop_entity", "stop_at",
        # (#620) max cap + the two battery tiers.
        "daily_max_runtime_min", "battery_assist_enabled",
        "battery_eligible_overnight",
        # (#688) per-load anti-cycling (minutes) — overrides the SwitchDevice
        # default window. Absent keeps the constructor default (never 0).
        "min_on_time_min", "min_off_time_min",
        # (#688, the remaining half) extra watts a fresh start needs on top
        # of the threshold — 0 (default) = today's behaviour.
        "start_reserve_w",
        # (#705) thermal comfort band — Phase 1 consumes them on climate
        # devices; stored against any device (Phase 2 opens switch loads).
        "comfort_entity", "comfort_target", "comfort_offset", "comfort_limit",
        # (#1081) heat on to the top in the planned cheap hours (default off)
        "preheat",
        # (#1020) a Schedule helper that sets the mode while it is on —
        # applied to switch loads only.
        "schedule_entity", "schedule_mode",
        # (#1048) the supply phase the load sits on
        "phase",
        # (#1021) wiring: this load sits behind the grid operator's relay
        "behind_operator_relay",
        # (#1323) a climate unit's mode: heat, cool, or by the forecast
        "hvac_mode",
        # (#812) the load's own tariff: a fixed rate or a price entity, and
        # its own meter. None set = the house tariff.
        "tariff_rate", "tariff_entity", "tariff_meter",
        # (#1341) the name the user gave the load — display only
        "name",
        # (#1081) a heat pump's COP against the outdoor temperature
        "cop_curve",
        # (#1081) …and where it comes from: flat, curve or learned
        "cop_source",
    )

    #: (#1586) The goal properties the ``update_device_config`` action takes:
    #: every one a screen can set. ``start_reserve_w`` has no row on any
    #: screen and stays out. The action's schema and its handler both read
    #: THIS, so neither can know a property the other refuses.
    ACTION_GOAL_PROPERTIES = tuple(
        prop for prop in GOAL_PROPERTIES if prop != "start_reserve_w")

    def own_name(self, device_id: str) -> str:
        """(#1341) The name the user gave this load, or ``""``."""
        goals = getattr(self, "_device_goals", None) or {}
        return clean_load_name((goals.get(device_id) or {}).get("name"))

    def name_for(self, device_id: str, automatic: Any) -> str:
        """(#1341) The ONE answer to "what is this load called": the user's
        own name when they gave one, else the automatic name (Energy
        dashboard, sensor, registration). The automatic name is remembered
        so clearing the own name brings it back without a restart."""
        auto = str(automatic or "") or device_id
        names = self.__dict__.setdefault("_auto_names", {})
        names[device_id] = auto
        return self.own_name(device_id) or auto

    def can_be_named(self, device_id: str) -> bool:
        """(#1341) May the user name this row here? A load, yes. A charger
        is named in its own setup and the battery row has no name to set: a
        name stored for either would be read by nothing."""
        live = (self._surplus_controller.get_device(device_id)
                if self._surplus_controller is not None else None)
        if live is not None and getattr(live, "is_ev", False) is True:
            return False
        try:
            row = self.get_devices_for_sensor().get(device_id) or {}
        except Exception:  # noqa: BLE001 — an unbuildable payload names nothing
            return False
        return row.get("device_type") not in ("ev_charger", "ev_charging", "battery")

    def automatic_name(self, device_id: str) -> str:
        """(#1341) The name the load has without the user's own."""
        return cast(str, (self.__dict__.get("_auto_names") or {}).get(device_id, ""))

    def phase_for(self, device_id: str) -> str:
        """(#1048) The phase the user put this load on, ``unknown`` until
        they say — the one answer for the shedder's row and the card."""
        goals = getattr(self, "_device_goals", None) or {}
        return load_phase((goals.get(device_id) or {}).get("phase"))

    def _apply_goals(self, device: Any) -> None:
        """Apply the persisted goal config onto a live device object.

        Only the surviving grounded-core keys are read; any extra keys from
        beta.18-persisted devices (daily_max_*, daily_target_energy_kwh,
        target_deadline) are silently ignored so upgrades load cleanly."""
        goals = self._device_goals.get(device.device_id)
        if not goals:
            return
        # (#1341) the user's own name, key-present-only. The live object was
        # built with the automatic name (or already carries the own one, an
        # Energy-dashboard row is named before it is built): remember the
        # automatic name once, then show the own name, or the automatic one
        # again when it was cleared.
        if "name" in goals:
            _did = device.device_id
            _auto = self.automatic_name(_did)
            if not _auto:
                _auto = str(getattr(device, "name", "") or _did)
                self.__dict__.setdefault("_auto_names", {})[_did] = _auto
            device.name = self.own_name(_did) or _auto
        # (#1048) key-present-only, like the anti-cycle windows below
        if "phase" in goals:
            device.phase = load_phase(goals.get("phase"))
        # (#1021) key-present-only, like the phase
        if "behind_operator_relay" in goals:
            device.behind_operator_relay = _goal_bool(
                goals.get("behind_operator_relay"))
        # (#1081) key-present-only; the device decides whether it counts
        if "preheat" in goals:
            device.preheat = _goal_bool(goals.get("preheat"))
        # (#812) key-present-only, like the phase: a heat pump's config row
        # seeds its tariff, a stored goal overrides the fields it names.
        from ..coordinator.device_tariff import TARIFF_KEYS, apply_tariff
        apply_tariff(device, {k: goals[k] for k in TARIFF_KEYS if k in goals})
        device.daily_min_runtime_sec = int(
            float(goals.get("daily_min_runtime_min", 0)) * 60
        )
        policy = str(goals.get("top_up_policy", "solar_only") or "solar_only")
        if policy not in ("solar_only", "cheap_hours"):
            # migrate a legacy 'always' off the removed value AND clean the
            # stored dict so the next _save_storage doesn't roundtrip it back
            policy = "solar_only"
            goals["top_up_policy"] = "solar_only"
        device.top_up_policy = policy
        device.stop_entity = str(goals.get("stop_entity", "") or "")
        device.stop_at = float(goals.get("stop_at", 0.0) or 0.0)
        # (#620) daily max cap (persisted → restored, the #559 HIGH-1 fix) +
        # the two battery tiers. All default off so an upgraded device with no
        # stored values behaves exactly as before. NOTE: the service stores
        # these as STRINGS ("True"/"False") — ``bool("False")`` is True in
        # Python, so parse with an explicit truthiness test, never bool().
        device.daily_max_runtime_sec = int(
            float(goals.get("daily_max_runtime_min", 0) or 0) * 60
        )
        device.battery_assist_enabled = _goal_bool(goals.get("battery_assist_enabled"))
        device.battery_eligible_overnight = _goal_bool(
            goals.get("battery_eligible_overnight")
        )
        # (#688) per-load anti-cycling. Applied ONLY when the key is present, so a
        # device that carries other goals but no anti-cycle override keeps its
        # constructor default window (unconditional set with a 0 default would
        # DISABLE anti-cycling — the very bug being fixed). Minutes → seconds.
        if "min_on_time_min" in goals:
            device.min_on_seconds = int(float(goals.get("min_on_time_min") or 0) * 60)
        if "min_off_time_min" in goals:
            device.min_off_seconds = int(float(goals.get("min_off_time_min") or 0) * 60)
        # (#705) comfort band. Key-present-only (the #688 pattern) so devices
        # without comfort goals keep their constructor values; plain setattr
        # so a comfort goal stored against a non-climate device lands as an
        # unused attribute instead of crashing the rebuild (Phase 2 reads it).
        # (#1020) The schedule, on switch loads only (key-present, the #688
        # pattern). It is read where the mode is read; nothing is written
        # into the stored mode.
        if isinstance(device, SwitchDevice):
            for _sk in ("schedule_entity", "schedule_mode"):
                if _sk in goals:
                    setattr(device, _sk, str(goals.get(_sk) or ""))
        # (#1323) a climate unit's mode, key-present-only: the goal overrides
        # the mode the unit was registered with. A value HA's climate does
        # not know is ignored, and a switch load has no mode to set.
        if "hvac_mode" in goals and hasattr(device, "hvac_setting"):
            _mode = str(goals.get("hvac_mode") or "").strip().lower()
            if _mode in CLIMATE_HVAC_MODES:
                device.hvac_mode = _mode
        # (#1081) a heat pump's COP curve, key-present-only; a device with
        # no COP (anything but a heat pump) has nothing to apply it to.
        if "cop_curve" in goals and hasattr(device, "cop_curve"):
            from ..coordinator.heat_cost import parse_cop_curve
            device.cop_curve = parse_cop_curve(goals.get("cop_curve"))
        if "cop_source" in goals and hasattr(device, "cop_source"):
            from ..coordinator.heat_cost import COP_SOURCES
            _src = str(goals.get("cop_source") or "").strip().lower()
            device.cop_source = _src if _src in COP_SOURCES else ""
        if "comfort_entity" in goals:
            device.comfort_entity = str(goals.get("comfort_entity", "") or "")
        for _ck in ("comfort_target", "comfort_offset", "comfort_limit"):
            if _ck in goals:
                try:
                    setattr(device, _ck, float(goals.get(_ck) or 0.0))
                except (TypeError, ValueError):
                    setattr(device, _ck, 0.0)

    def seed_goals(self, device_id: str, goals: "Dict[str, Any]") -> None:
        """Stage goal fields before registration (register_surplus_device
        one-call path). Unknown properties are dropped."""
        clean = {k: v for k, v in goals.items() if k in self.GOAL_PROPERTIES}
        if clean:
            self._device_goals.setdefault(device_id, {}).update(clean)

    async def async_update_device_goal(
        self, device_id: str, prop: str, value: Any
    ) -> None:
        """Set one goal property, persist it, and apply it live (#559)."""
        if prop not in self.GOAL_PROPERTIES:
            raise ValueError(f"Unknown goal property: {prop}")
        if prop == "name":
            if not self.can_be_named(device_id):
                raise ValueError(f"{device_id} is not named here")
            value = clean_load_name(value)
        async with self._goal_write_lock:
            goals = self._device_goals.setdefault(device_id, {})
            goals[prop] = value
            device = self._surplus_controller.get_device(device_id)
            if device:
                self._apply_goals(device)
            if prop == "name":
                self._rename_rows(device_id)
            # (#1048) the shedder reads the phase off its own row: put it
            # there now, not at the next registry sync
            if prop == "phase" and self._load_manager is not None:
                row = self._load_manager._devices.get(device_id)
                if isinstance(row, dict):
                    row["phase"] = load_phase(value)
            await self._save_storage()
        _LOGGER.info("Device goal updated: %s.%s = %s", device_id, prop, value)

    def _rename_rows(self, device_id: str) -> None:
        """(#1341) Put a changed name on the rows that copied it: the
        Energy-dashboard record and the load manager's row. Nothing is
        rebuilt — a rename must not touch a running load."""
        for record in self._devices:
            if record.device_id == device_id:
                record.name = self.name_for(
                    device_id, self.automatic_name(device_id) or record.name)
        lm = self._load_manager
        row = lm._devices.get(device_id) if lm is not None else None
        if isinstance(row, dict) and "friendly_name" in row:
            row["friendly_name"] = self.name_for(
                device_id, self.automatic_name(device_id) or row["friendly_name"])

    def _register_service_devices(self) -> None:
        """(Re-)register all persisted service registrations with the
        surplus controller."""
        from ..devices.base import DeviceControlMode
        for device_id, spec in self._service_registrations.items():
            # (#1419) a registration saved before the security rule
            if is_security_entity(self.hass, spec.get("entity_id"), chosen=True):
                self._note_security_exclusion(device_id, spec.get("name") or device_id)
                continue
            device: Any
            device = surplus_device_from_spec(self.hass, device_id, spec)
            # (#890) the spec is the SEED; a persisted drag outranks it.
            device.priority = self._service_device_priority(device_id, spec)
            try:
                device.control_mode = DeviceControlMode(
                    spec.get("control_mode", "surplus")
                )
            except ValueError:
                device.control_mode = DeviceControlMode.SURPLUS
            if spec.get("depends_on"):
                device.depends_on = list(spec["depends_on"])
            self._apply_goals(device)
            # (#559) adopt a load that is physically ON after a restart.
            # (#779) The mode gate that used to sit here now lives inside
            # _adopt_ownership: the BELIEF is adopted at every mode (Off is
            # monitoring), only the ownership CLAIM is gated. Two copies of
            # one policy is how the third copy gets forgotten — it was.
            device.adopt_if_running()
            self._surplus_controller.register_device(device)
        if self._service_registrations:
            _LOGGER.info(
                "Re-registered %d persisted service device(s): %s",
                len(self._service_registrations),
                ", ".join(self._service_registrations),
            )

    async def async_register_service_device(
        self, spec: Dict[str, Any]
    ) -> Dict[str, Any]:
        """Register a surplus device from the register_surplus_device
        service — persisted, so it survives restarts (#559 Phase 0).

        Returns a summary dict for the service response.
        """
        device_id = spec["device_id"]
        # (#662) This is the ONLY multi-dependency write path SEM has (the UI
        # select is single-value), and it was the one with no cycle guard.
        # Validate against the current graph BEFORE storing, so the edges
        # being checked aren't already in it.
        # Self-dependency is caught by the same call — ``_dependency_would_cycle``
        # returns True for device_id == parent (this path has no separate
        # self-filter the way ``async_set_dependency`` does).
        requested_deps = [str(d) for d in (spec.get("depends_on") or [])]
        safe_deps = []
        for dep in requested_deps:
            if self._dependency_would_cycle(device_id, dep):
                _LOGGER.warning(
                    "register_surplus_device %s: dropped circular dependency "
                    "on %s (would deadlock both devices); registering without "
                    "it", device_id, dep,
                )
                continue
            safe_deps.append(dep)
        spec = {**spec, "depends_on": safe_deps}
        stored = {
            "entity_id": spec.get("entity_id", ""),
            "name": spec.get("name") or device_id,
            "priority": spec.get("priority", 5),
            # (#744) A caller who gave no rating gets no rating STORED. Baking
            # 1 kW in here is the guess at its most durable — it outlives the
            # process that invented it and comes back from disk as fact.
            # ``surplus_device_from_spec`` applies (and labels) the placeholder.
            "rated_power": spec.get("rated_power") or 0,
            "power_entity_id": spec.get("power_entity_id"),
            "energy_entity_id": spec.get("energy_entity_id"),  # #600
            # (#847) creation default "off" - restore path keeps "surplus"
            # for legacy stores that predate the persisted mode.
            "control_mode": spec.get("control_mode", "off"),
            "depends_on": list(spec.get("depends_on") or []),
            # (#569) device kind + climate params — persisted so a climate
            # AC rehydrates as a ClimateDevice (not a SwitchDevice) on restart.
            "device_type": (spec.get("device_type") or "switch").lower(),
            "hvac_mode": spec.get("hvac_mode", "cool"),
            "target_temperature": spec.get("target_temperature"),
        }
        self._service_registrations[device_id] = stored
        # keep the mode-overrides map consistent (same value, two readers)
        self._control_mode_overrides[device_id] = stored["control_mode"]
        # (Re-)create the live device — replaces any previous instance
        # under the same id.
        from ..devices.base import DeviceControlMode
        device = surplus_device_from_spec(self.hass, device_id, stored)
        # (#890) A re-registration must not undo the user's drag: the spec
        # priority is the seed, the override store is the slot.
        device.priority = self._service_device_priority(device_id, stored)
        try:
            device.control_mode = DeviceControlMode(stored["control_mode"])
        except ValueError:
            device.control_mode = DeviceControlMode.OFF  # (#847)
            stored["control_mode"] = "off"
        if stored["depends_on"]:
            device.depends_on = list(stored["depends_on"])
        self._apply_goals(device)
        self._surplus_controller.register_device(device)
        # Dedupe: if auto-discovery already registered this switch under an
        # energy_dashboard_* id, drop that instance — two device objects
        # driving one switch WILL fight. The explicit registration wins.
        self._drop_discovered_duplicates(device_id, stored["entity_id"])
        await self._save_storage()
        summary = {
            "device_id": device_id,
            "name": stored["name"],
            "entity_id": stored["entity_id"],
            # (#890) the EFFECTIVE slot — what the allocator will use
            "priority": device.priority,
            "rated_power": stored["rated_power"],
            "control_mode": stored["control_mode"],
            "device_type": stored["device_type"],
            "total_devices": len(self._surplus_controller._devices),
        }
        if stored["device_type"] == "climate":
            summary["hvac_mode"] = stored["hvac_mode"]
            summary["target_temperature"] = stored["target_temperature"]
        return summary

    async def async_unregister_service_device(self, device_id: str) -> bool:
        """Remove a service registration (and its live device).

        Returns True when something was removed."""
        if device_id not in self._service_registrations:
            # Auto-discovered devices are owned by ED discovery — removing
            # them here would be silently undone by the next refresh.
            return False
        self._service_registrations.pop(device_id, None)
        self._control_mode_overrides.pop(device_id, None)
        self._device_goals.pop(device_id, None)
        if self._surplus_controller.get_device(device_id):
            self._surplus_controller.unregister_device(device_id)
        await self._save_storage()
        return True

    def _drop_discovered_duplicates(
        self, service_device_id: str, entity_id: str
    ) -> None:
        """Unregister ED-discovered devices that drive the same entity."""
        if not entity_id:
            return
        for did, dev in list(self._surplus_controller._devices.items()):
            if did == service_device_id or not did.startswith("energy_dashboard_"):
                continue
            if getattr(dev, "entity_id", None) == entity_id:
                _LOGGER.info(
                    "Dropping auto-discovered %s — entity %s is now "
                    "explicitly registered as %s",
                    did, entity_id, service_device_id,
                )
                self._surplus_controller.unregister_device(did)

    async def async_refresh_devices(self) -> None:
        """Read Energy Dashboard, discover controls, build device list, sync."""
        # (#748) Reconcile persisted charger-duplicate rows FIRST, before the
        # early-returns below. A persisted ``load_device_<slug>`` smart-switch
        # dup is immortal regardless of ED shape (the sync's prune spared every
        # ``load_device_*`` key; since #1419 only a charger's, and LoadManagement
        # no longer loads the rest), so an install with a charger but NO Energy
        # Dashboard individual devices — where the two returns below skip the
        # sync entirely — would otherwise keep its duplicate forever. This pass
        # depends only on the charger rows + LoadManagement._devices, not on the
        # ED, so it runs on every refresh (incl. the 35 s rediscovery, by which
        # time the charger rows are populated).
        await self._reconcile_charger_dups_and_persist()

        energy_config = await read_energy_dashboard_config(self.hass)
        if not energy_config:
            _LOGGER.info("Energy Dashboard not configured, no devices to register")
            return

        individual_devices = get_all_individual_devices(energy_config, self.hass)
        if not individual_devices:
            _LOGGER.info("No individual devices in Energy Dashboard")
            return

        # (#650) One-time adoption: users who toggled critical/controllable
        # BEFORE the override stores existed have their choice only in the
        # LoadManagement store. Read it once into the registry so the upgrade
        # doesn't hand them the very reset this issue is about.
        await self._adopt_legacy_device_flags()

        devices: List[UnifiedDevice] = []

        for position, dev_info in enumerate(individual_devices, start=1):
            energy_sensor = dev_info.get("energy_sensor", "")
            power_sensor = dev_info.get("power_sensor")
            name = dev_info.get("name", "")
            is_ev = dev_info.get("is_ev", False)

            # (#744) Lights are not imported — see
            # ``LoadDeviceDiscovery._is_light_fixture`` for the rule and the
            # why. It was added to that class only, and that class's ED
            # importer is dead on a live install: its one caller
            # (``LoadManagement._discover_devices``) early-returns as soon as
            # ``_unified_registry_active`` is set, which ``__init__.py`` does
            # right after this registry initializes. So the filter ran once on
            # the legacy pass and THIS loop — which re-derives the whole roster
            # from the Energy Dashboard on every refresh — put the lights
            # straight back (PROD, beta.1: "Garage / Carport Licht" and
            # "Girlande" still on the planner card). One rule, applied at the
            # boundary that actually runs. Because the roster is re-derived,
            # an already-imported light retires itself on the next refresh —
            # there is no sweep to get wrong.
            if not is_ev and self._discovery._is_light_fixture(energy_sensor):
                _LOGGER.info(
                    "Skipping Energy Dashboard device '%s' (%s): light "
                    "fixture — monitored by HA's Energy Dashboard, not "
                    "imported into SEM (no energy-management use case)",
                    name, energy_sensor,
                )
                continue

            # (#1419) A security device (camera, alarm, lock, siren) is never
            # a load: switching it off to save watts stops recording, the
            # alarm or the lock. It is not listed and never controlled; its
            # energy still counts in the home total, which the meters give.
            if not is_ev and (is_security_entity(self.hass, energy_sensor)
                              or is_security_entity(self.hass, power_sensor)):
                _LOGGER.info(
                    "Skipping Energy Dashboard device '%s' (%s): security "
                    "device — SEM never lists or controls it", name, energy_sensor)
                # a door-lock verdict from an unmarked lock is the safe side,
                # not a certainty: name it, known before or not
                _weak = "security" not in (
                    security_role_of(self.hass, energy_sensor),
                    security_role_of(self.hass, power_sensor))
                self._note_security_exclusion(
                    UnifiedDevice(energy_sensor=energy_sensor,
                                  power_sensor=power_sensor, name=name,
                                  priority=position, is_ev=False).device_id, name,
                    always=_weak)
                continue

            # Build a temporary device to get device_id
            temp = UnifiedDevice(
                energy_sensor=energy_sensor,
                power_sensor=power_sensor,
                name=name,
                priority=position,
                is_ev=is_ev,
            )
            device_id = temp.device_id
            # (#1341) the user's own name wins over the Energy dashboard's
            name = self.name_for(device_id, name)

            # Manual mapping takes precedence over auto-discovery
            has_manual = energy_sensor in self._manual_mappings
            # (#1419) a mapping saved before the security rule is re-checked:
            # a camera's switch is never a load's control, whoever chose it
            if has_manual and is_security_control(
                    self.hass, self._manual_mappings[energy_sensor], chosen=True):
                self._note_security_exclusion(device_id, name)
                has_manual = False
            if has_manual:
                control: dict[str, Any] | None
                control = self._manual_mappings[energy_sensor]
            else:
                control = self._discovery.discover_control_for_energy_device(
                    energy_sensor, power_sensor
                )

            # (#744) The Energy Dashboard's individual-device UI collects only the
            # kWh energy sensor — ``stat_rate``/``stat_power`` is virtually never
            # set for a load, so ``power_sensor`` is None here and the priority
            # payload reads 0 W: a power-only Shelly PM mini at 400 W renders
            # "Off" and shows the 1 kW rated placeholder (@Azlinon, beta.12).
            # Derive the load's OWN companion power sensor from its HA device,
            # mirroring solar/grid/battery (``_derive_missing_power_sensors``,
            # #250) and the #600 load factory. Done AFTER control discovery ON
            # PURPOSE: control/shed eligibility keys off the ED-configured power
            # link (brand matching in ``_find_control_by_integration``), so a
            # DERIVED sensor must never reach it — a display fix must not turn a
            # load controllable. The derived value feeds the payload, the surplus
            # sync and the load-manager sync (all read ``device.power_sensor``).
            if not power_sensor:
                power_sensor = _find_load_power_sensor(self.hass, energy_sensor)

            # Priority override from drag-and-drop wins; else the default seed.
            # (#576) non-EV loads seed BELOW the battery band so the default
            # order is EV → battery → loads (loads yield to battery charging
            # until dragged above it). EV rows are suppressed here (sourced from
            # the charger config), so their seed is immaterial — leave as-is.
            seed = position if is_ev else position + _LOAD_PRIORITY_BASE
            priority = self._priority_overrides.get(device_id, seed)

            _crit, _host = self._critical_for(
                device_id, name, energy_sensor, power_sensor,
                (control or {}).get("entity") if isinstance(control, dict) else None)
            device = UnifiedDevice(
                energy_sensor=energy_sensor,
                power_sensor=power_sensor,
                name=name,
                priority=priority,
                is_ev=is_ev,
                control=control,
                has_manual_mapping=has_manual,
                # (#650) re-apply the user's flags — the rebuild is exactly
                # where they used to be lost.
                is_critical=_crit,
                host_guard=_host,
                controllable_override=self._controllable_overrides.get(device_id),
            )
            devices.append(device)

        # Sort by priority
        devices.sort(key=lambda d: d.priority)
        self._devices = devices

        _LOGGER.info(
            "UnifiedDeviceRegistry: %d devices from Energy Dashboard "
            "(%d controllable, %d manual mappings)",
            len(devices),
            sum(1 for d in devices if d.is_controllable),
            sum(1 for d in devices if d.has_manual_mapping),
        )

        # (#576) Preserve any rating the live loads self-calibrated to BEFORE
        # the rebuild replaces them (else the learned value resets to the 1 kW
        # floor and the card drops back to a 1 kW placeholder after every drag /
        # 35 s re-discovery / restart).
        dirty = self._capture_calibrated_ratings()

        # (#586) Snapshot each live device's accrued daily runtime BEFORE the
        # rebuild resets it. _sync_to_surplus_controller recreates every
        # auto-discovered (energy_dashboard_*) device as a fresh object with
        # _daily_runtime_accumulated_sec = 0.0, so without this the DAGDOEL
        # progress bar ("X/Y u op zon vandaag") reset to 0 on every 35 s
        # re-discovery / drag — not just the startup restore fixed in __init__.
        runtime_snapshot = self._capture_accrued_runtimes()

        # Sync to both systems
        self._sync_to_surplus_controller()
        # (#748) _sync_to_load_manager now also drops charger-duplicate rows
        # from LoadManagement._devices (the data-layer fold #700 never did) —
        # including any ED row it just re-added that names a charger entity. If
        # it removed any, de-persist immediately — the row lives in
        # LoadManagement's OWN store and is otherwise reloaded on every restart
        # (its prune spared all load_device_* keys before #1419). Without this, the fix only
        # helps installs that never had the duplicate.
        if self._sync_to_load_manager():
            try:
                await self._load_manager._save_device_configuration()
            except Exception as e:  # never let a persist hiccup break discovery
                _LOGGER.debug(
                    "#748 de-persist after charger-dup prune failed: %s", e)

        # (#586) Re-apply the runtime snapshot onto the rebuilt devices.
        self._restore_accrued_runtimes(runtime_snapshot)

        # (#622) The in-memory snapshot above only carries runtime that was
        # already live in this process. A device that appears for the FIRST
        # time after a restart — e.g. an auto-discovered load whose switch
        # entity wasn't ready at setup, so it's created only by the 35 s
        # delayed re-discovery — has no snapshot entry and comes back at 0.0.
        # Re-apply the persisted runtime from the coordinator's storage so its
        # daily-target progress survives instead of resetting to 0 and re-running
        # the whole target every restart (alexmc1510's pool pump).
        if self._runtime_restore_hook is not None:
            try:
                self._runtime_restore_hook()
            except Exception as e:  # never let restore break discovery
                _LOGGER.debug("Runtime restore hook failed: %s", e)

        # (#576) Re-apply the learned rating to the rebuilt devices, and seed a
        # rating from the power sensor's history for any load we haven't learned
        # yet. Persist once if anything changed.
        if (await self._seed_and_apply_ratings()) or dirty:
            await self._save_storage()

    def _sync_to_surplus_controller(self) -> None:
        """Create ControllableDevice objects and register with SurplusController.

        Skips EV charger — it's registered separately in __init__.py with
        special CurrentControlDevice config (phases, min/max current, service).
        """
        # (#1067) Who was built from a saved rating is this sync's answer only.
        self._built_from_store.clear()
        # Unregister old registry-managed devices (prefix: energy_dashboard_).
        # (#559) NEVER wipe a SERVICE-registered device, even when the user
        # picked an energy_dashboard_* id: the wipe removed it and the rebuild
        # below then SKIPPED recreating it (the entity-dedup correctly treats
        # the switch as service-owned) — so the device vanished entirely on
        # every re-discovery (the 35s delayed one after each restart included)
        # and the load never ran again (alexmc1510's pool pump). Ownership by
        # construction: service registrations survive discovery syncs with
        # their live object (and accrued daily runtime) intact.
        existing_ids = list(self._surplus_controller._devices.keys())
        for did in existing_ids:
            if did.startswith("energy_dashboard_") and did not in self._service_registrations:
                self._surplus_controller.unregister_device(did)

        # (#748 seam) The charger-identity fold has to happen HERE too, not
        # only in the card payload and the LoadManagement prune. This roster is
        # what the daytime surplus loop drives AND what the #638 energy
        # planner packs (``get_devices_sorted()``) — registering a row that
        # controls a charger's stop switch lets load management reach for the
        # charger behind the EV controller's back, and plans the same physical
        # charger twice.
        charger_entities = self._configured_charger_entities()
        # (#1409) …and the heat pump / hot water fold, for the same reasons:
        # a twin here is driven beside SEM's own pump and planned twice.
        direct_entities = self._direct_registration_entities()
        appliance_devices = self._direct_appliance_devices()

        # (#882 follow-up) The wrong-unit repair follows the MAPPING, not the
        # device. Its clear used to live inside the current-control branch
        # only, so every other way of reconfiguring the device — removing
        # the mapping (back to its discovered switch), remapping it as a
        # switch, switching "controllable" off, service-registering the id —
        # never reached it, and the persistent repair for an entity SEM no
        # longer pointed at outlived the mapping (02.09 live proof on the
        # towel heater). Track who actually reached the current path; every
        # other device in the roster is cleared after the walk, in one place.
        reached_current_path: set[str] = set()

        for device in self._devices:
            if device.is_ev:
                continue  # EV charger handled by __init__.py
            if not device.is_controllable:
                continue
            if self._is_charger_duplicate(device, charger_entities):
                _LOGGER.debug(
                    "#748 not registering %s for surplus — it is a configured "
                    "charger's own entity", device.device_id,
                )
                continue
            if (device.device_id not in self._service_registrations
                    and self._is_direct_twin(
                        device, direct_entities, appliance_devices)):
                _LOGGER.debug(
                    "#1409 not registering %s for surplus — it is the same "
                    "appliance as a heat pump / hot water SEM controls",
                    device.device_id,
                )
                continue

            control: Any
            control = device.control
            control_type = control.get("type", "switch") if control else "switch"

            # (#559) id collision: the discovery row's id is service-registered
            # (user picked the energy_dashboard_* namespace) — the service
            # device owns it; re-registering here would overwrite the explicit
            # object (rated_power, goals, runtime) with a discovery snapshot.
            if device.device_id in self._service_registrations:
                _LOGGER.debug(
                    "Skipping auto-discovered %s — id is service-registered",
                    device.device_id,
                )
                continue

            if control_type in ("switch", "input_boolean"):
                entity = control.get("entity", "")
                # (#559 Phase 0) dedupe: an explicitly service-registered
                # device owns its switch — don't spawn a second controller
                # for the same entity from auto-discovery.
                if entity and any(
                    spec.get("entity_id") == entity
                    for spec in self._service_registrations.values()
                ):
                    _LOGGER.debug(
                        "Skipping auto-discovered %s — %s is service-registered",
                        device.device_id, entity,
                    )
                    continue
                surplus_device = device_class_for_control(entity)(
                    hass=self.hass,
                    device_id=device.device_id,
                    name=device.name,
                    # (#576) persisted self-calibrated rating wins over the raw
                    # sensor (0 W when off → the 1 kW default), so the learned
                    # value survives the rebuild.
                    rated_power=self._initial_rated_power(
                        device.device_id, device.power_sensor),
                    priority=device.priority,
                    entity_id=entity,
                    power_entity_id=device.power_sensor,
                    # #600 — discovered devices carry an energy_sensor too; pass
                    # it so an energy-only individual device (power_sensor None)
                    # derives live power. The power_sensor, when present, still
                    # wins in observed_power_w (it IS the autodetected companion).
                    energy_entity_id=device.energy_sensor,
                )
                # Apply persisted control mode (#49)
                from ..devices.base import DeviceControlMode
                # (#805) No explicit choice → monitor only. See
                # DEFAULT_DISCOVERED_CONTROL_MODE: SEM does not actuate what
                # it found by itself until the user opts it in.
                mode_str = self.control_mode_for(device.device_id)
                try:
                    surplus_device.control_mode = DeviceControlMode(mode_str)
                except ValueError:
                    surplus_device.control_mode = DeviceControlMode(
                        DEFAULT_DISCOVERED_CONTROL_MODE)
                # (#122/#576) re-apply the persisted "Requires" link so a
                # rebuild doesn't wipe it — the root cause of "separated all
                # the time" (every drag/discovery/restart rebuilds the device).
                deps = self._dependency_overrides.get(device.device_id)
                if deps:
                    surplus_device.depends_on = list(deps)
                self._apply_goals(surplus_device)
                # (#559/#779) unconditional — the claim's gate is inside
                # _adopt_ownership, see the twin call site above.
                surplus_device.adopt_if_running()
                self._surplus_controller.register_device(surplus_device)

            elif control_type == "current":
                reached_current_path.add(device.device_id)
                self._register_current_control(device, control)

            elif control_type == "service":
                # Service-based control (e.g., keba.set_current) — create SwitchDevice
                # with the control entity (won't actually use switch turn_on/off but
                # surplus controller will manage it)
                _LOGGER.debug(
                    "Skipping service-based device %s for surplus (EV handled separately)",
                    device.device_id,
                )

        # (#882 follow-up) see above — the raise/clear on the current path is
        # _register_current_control's; everything else is by definition no
        # longer under current control and carries no wrong-unit repair.
        from ..coordinator.repair_issues import (
            clear_load_current_control_wrong_unit,
        )
        for device in self._devices:
            if device.is_ev or device.device_id in reached_current_path:
                continue
            clear_load_current_control_wrong_unit(self.hass, device.device_id)

    def _register_current_control(self, device: UnifiedDevice, control: Any) -> None:
        """Register a current-controlled load — unless its entity is watts.

        (#882) ``CurrentControlDevice`` is the EV-charger class: amperes,
        defaulting to 6–32. A variable LOAD — a my-PV AC-THOR, an immersion
        element, a heat rod — publishes a setpoint in WATTS, and aiming the
        charger class at one produces a device that can never be written a
        meaningful value. It was not merely wrong, it was silent: no write, no
        error, ``Allocated surplus: 0 W`` indefinitely, and the load counted
        as a charger in diagnostics ("Chargers: 1 (number)" on the reporter's
        install, for a water heater).

        The watt-modulating class this actually needs is #880. Until it
        exists, refuse the pairing and SAY so — #799's rule that a silent
        no-op is not an answer.

        Deliberately narrow: only a POWER-native entity is refused.
        ``native_power_scale`` is the same generic check #749 built for the
        battery setpoint (one rule, two consumers, no laxer second copy), and
        it returns None for an ampere entity, an unlabelled number, or one
        that cannot be read — all of which register exactly as before. An
        entity that is merely unavailable at setup is not evidence of the
        wrong unit, and must not cost a working device its registration.
        """
        entity = control.get("entity", "") or ""
        scale = None
        if entity:
            try:
                from ..coordinator.power_control import native_power_scale
                # require_explicit_unit: only an entity that DECLARES a
                # power unit is refused. A bare number could just as well be
                # amperes — plenty of charger integrations publish one — and
                # refusing those would break working installs to fix a
                # different fault.
                scale = native_power_scale(
                    self.hass, entity, require_explicit_unit=True)
            except Exception:  # noqa: BLE001 — a probe never costs a setup
                scale = None
        # (#880) …and when it declares NO unit, its RANGE still answers.
        # @jonasbkarlsson reproduced #880 on a plain Home Assistant number
        # helper, which carries a unit only if its owner typed one — so the
        # unit probe above says nothing about exactly the install the issue
        # was filed from. A control whose ceiling is past any charger's is
        # not an ampere knob: 32 A is the top of every EVSE SEM supports,
        # and the #882 pairing is a 0-9000 entity. This is evidence, not a
        # guess, and it runs only where the unit gave no answer — an entity
        # that DECLARES amperes is still a charger, whatever its range.
        if scale is None:
            # ONLY where the unit gave no answer. ``native_power_scale``
            # returns None for two different facts — "declares no unit" and
            # "declares a unit that is not power" — and an entity that says
            # AMPERES is a charger whatever its range. Reading the attribute
            # is the only way to tell those apart.
            _st: Any
            _st = self.hass.states.get(entity)
            _attrs: Any
            _attrs = getattr(_st, "attributes", None)
            _readable = isinstance(_attrs, dict) and _st.state not in (
                "unavailable", "unknown", None, "")
            _declared = (str(_attrs.get("unit_of_measurement") or "").strip()
                         if _readable else "")
            try:
                _ceiling = float(control.get("max_value") or 0.0)
            except (TypeError, ValueError):
                _ceiling = 0.0
            # (#925) An entity SEM could not read has not "declared no unit" —
            # it has not answered. Only a live read that came back empty opens
            # the range question; an unreadable one keeps today's behaviour,
            # which is what #882's own test asks for (a device that vanishes
            # for a cycle must not be re-typed under SEM's feet).
            if _readable and not _declared and _ceiling > MAX_PLAUSIBLE_CHARGER_AMPS:
                scale = 1.0
                _LOGGER.info(
                    "Load %s (%s): %s declares no unit but ranges to %.0f — "
                    "past any charger's %d A, so it is a watt setpoint (#880).",
                    device.name, device.device_id, entity, _ceiling,
                    MAX_PLAUSIBLE_CHARGER_AMPS,
                )

        if scale is not None:
            # (#880) A POWER entity under "current" control. #882 could only
            # refuse this pairing — current control writes amperes and SEM had
            # no class that writes watts. It has one now, and the entity
            # itself says which: route, don't refuse. The user keeps the
            # configuration they already made and the load starts following
            # the surplus on upgrade.
            st = self.hass.states.get(entity)
            unit = ""
            if st is not None and isinstance(getattr(st, "attributes", None), dict):
                unit = str(st.attributes.get("unit_of_measurement") or "")
            _LOGGER.info(
                "Load %s (%s) is set to CURRENT control but %s is a POWER "
                "entity (%s) — driving it as a watt setpoint (#880).",
                device.name, device.device_id, entity, unit or "no unit",
            )
            try:
                from ..coordinator.repair_issues import (
                    clear_load_current_control_wrong_unit,
                )
                clear_load_current_control_wrong_unit(self.hass, device.device_id)
            except Exception:  # noqa: BLE001
                pass
            _watt_load = PowerSetpointDevice(
                hass=self.hass,
                device_id=device.device_id,
                name=device.name,
                rated_power=self._initial_rated_power(
                    device.device_id, device.power_sensor),
                priority=device.priority,
                entity_id=entity,
                power_entity_id=device.power_sensor,
                energy_entity_id=getattr(device, "energy_sensor", None),
            )
            # (#1344) its stored goals — the comfort band among them — were
            # never put on the live object on this path
            self._apply_saved_load_choices(_watt_load)
            self._apply_goals(_watt_load)
            self._surplus_controller.register_device(_watt_load)
            return

        try:
            from ..coordinator.repair_issues import (
                clear_load_current_control_wrong_unit,
            )
            clear_load_current_control_wrong_unit(self.hass, device.device_id)
        except Exception:  # noqa: BLE001
            pass

        # (#1344) a load, not a car: it carries the comfort band
        surplus_device = BandedCurrentLoad(
            hass=self.hass,
            device_id=device.device_id,
            name=device.name,
            priority=device.priority,
            min_current=float(control.get("min_value", 6)),
            max_current=float(control.get("max_value", 32)),
            phases=1,
            voltage=230.0,
            current_entity_id=entity,
            power_entity_id=device.power_sensor,
        )
        # (#976) what the current entity's platform implies for control —
        # the same producer every charger builder calls: a load whose
        # current control is an OCPP maximum-current number would otherwise
        # be "stopped" with a 0 A profile the charge point keeps.
        from ..hardware_detection import wire_current_entity
        wire_current_entity(self.hass, surplus_device, device.device_id, entity)
        self._apply_saved_load_choices(surplus_device)
        self._apply_goals(surplus_device)     # (#1344) as on every other path
        self._surplus_controller.register_device(surplus_device)

    def _apply_saved_load_choices(self, live: PowerSetpointDevice | BandedCurrentLoad) -> None:
        """(#1344) The user's Mode and "Requires" link, put back on a load
        this path rebuilds — as the switch path has done since #49 / #122.

        A load driven by a watt or ampere setpoint was rebuilt with the
        class default on every restart, re-discovery and reorder: a heating
        rod the user had set to Solar came back as peak-only, so SEM
        stopped driving it — a tank under its too-cold limit included."""
        from ..devices.base import DeviceControlMode
        try:
            live.control_mode = DeviceControlMode(
                self.control_mode_for(live.device_id))
        except ValueError:
            live.control_mode = DeviceControlMode(DEFAULT_DISCOVERED_CONTROL_MODE)
        except AttributeError:
            # a registry with no stores yet (built bare) has no saved choice
            return
        deps = getattr(self, "_dependency_overrides", {}).get(live.device_id)
        if deps:
            live.depends_on = list(deps)

    def _note_security_exclusion(self, device_id: str, name: str, *,
                                 always: bool = False) -> None:
        """(#1419) A device SEM knew before and now leaves alone because it
        is a security device is named in a Repair — never a silent drop. A
        device SEM never knew is skipped quietly."""
        known = (set(self._control_mode_overrides) | set(self._priority_overrides)
                 | set(self._critical_overrides) | set(self._service_registrations)
                 | set(getattr(self, "_device_goals", {}) or {}))
        if device_id not in known and not always:
            return
        names = self.__dict__.setdefault("_security_excluded", {})
        if names.get(device_id) == name:
            return
        names[device_id] = name
        from ..coordinator.repair_issues import raise_security_devices_not_used
        raise_security_devices_not_used(self.hass, sorted(names.values()))

    def control_mode_for(self, device_id: str) -> str:
        """What a device may do: the user's choice, else the discovery default.

        (#895) The ONE answer for every reader — the surplus sync, the load-
        manager sync and the card payload. #805 lowered the default to
        monitor-only, but each reader carried its own ``"peak_only"``
        literal, so the change reached the surplus side and missed the
        shedder: a first install still fed every discovered device to
        emergency shedding (forum #30 — a Span panel and a backup battery
        switched off circuit by circuit, HA's own supply included).
        """
        # (#896) A service registration's mode lives in its spec — that is
        # what the live object is built from at boot and what the card row
        # shows. The override map mirrors it from the same writers; a legacy
        # spec that predates the mirror would otherwise read as "off" here
        # while running as "surplus" there.
        spec = self._service_registrations.get(device_id)
        if spec is not None:
            mode = spec.get("control_mode", "surplus")
        else:
            mode = self._control_mode_overrides.get(
                device_id, DEFAULT_DISCOVERED_CONTROL_MODE)
        # (#896) The surplus engine stops a load when the surplus ends: for a
        # router or HA host that is the same cut shedding would make. While
        # the guard stands, "surplus" reads as peak-only (which never sheds
        # it); lifting the guard gives the user's choice back.
        if mode == "surplus" and device_id in getattr(self, "_host_guarded", ()):
            return "peak_only"
        return cast(str, mode)

    def _critical_for(self, device_id: str, name: str, *entities: str | None) -> tuple[Any, ...]:
        """(#896) ``(is_critical, host_guard)``: the user's flag when they
        set one (either way), else the host/network guard's default."""
        ents = [e for e in entities if e]
        host = looks_like_host(
            device_id, name, *ents, *(area_name_of(self.hass, e) for e in ents))
        explicit = self._critical_overrides.get(device_id)
        # a registry built bare (tests, early boot) has no set yet
        guarded = self.__dict__.setdefault("_host_guarded", set())
        if explicit is None and host:
            guarded.add(device_id)
        else:
            guarded.discard(device_id)
        return (host if explicit is None else bool(explicit)), host

    def _sync_to_load_manager(self) -> bool:
        """Populate LoadManagement._devices dict from registry devices.

        Removes old pattern-discovered / manually-added devices that aren't
        from this registry, keeping only:
        - Devices managed by this registry (``energy_dashboard_*``)
        - Per-charger EV entries registered separately by ``__init__.py``
          (``load_device_<charger_id>`` for every ``ev_chargers[i].id``)

        #436: pre-fix this only spared the legacy hardcoded
        ``load_device_ev_charger`` key. After #436 makes the key
        per-charger, the second / third / Nth charger's entry uses
        ``load_device_ev_charger_1`` etc. — these were silently pruned
        on every device_registry sync. Widened to spare any
        ``load_device_*`` key so the multi-charger fix actually sticks.
        """
        if not self._load_manager:
            return False

        # Keep exactly three things: what this registry currently derives, the
        # per-charger EV rows, and explicit service registrations. Everything
        # else in LoadManagement's dict is stale.
        #
        # (#744) The ``energy_dashboard_`` PREFIX used to be the keep rule,
        # because it means "registry-managed" — but that stops being true the
        # moment the registry stops deriving that row. LoadManagement keeps its
        # own store and reloads it at init, so a row the registry dropped (a
        # light; an entity the user removed from the Energy Dashboard) was
        # immortal here: shed-eligible, in diagnostics, forever. The surplus
        # sync has always healed this by construction — it unregisters every
        # ``energy_dashboard_*`` device before re-adding the ones it knows —
        # so this is the same rule on the other side of the seam.
        # (#896) The roster the shedder sees is the roster the card shows.
        # An explicit ``register_surplus_device`` registration owns its
        # switch: the ED twin for the same entity is folded into it (as the
        # card payload already does), and the registration itself gets a
        # row — below, after the ED loop, so it wins an id collision too.
        # Before this the roster was the ED list alone: a service-registered
        # load set to peak_only was shed by NOBODY (the surplus controller
        # leaves peak_only to the load manager, and the load manager had
        # never heard of it) and the plan counted its kilowatts as
        # uncontrolled.
        service_entities = {
            spec.get("entity_id")
            for spec in self._service_registrations.values()
            if spec.get("entity_id")
        }
        written: set[str] = set()
        # (#1409) The heat pump / hot water twin is folded here too. The
        # surplus sync no longer registers it, so its row here would read
        # "not surplus-managed" and the shedder would take it as its own:
        # switched behind the heat pump, on a row the card no longer shows.
        # Left out, the prune below drops a row an earlier pass wrote.
        direct_entities = self._direct_registration_entities()
        appliance_devices = self._direct_appliance_devices()

        for device in self._devices:
            device_id = device.device_id
            control = device.control
            if device_id in self._service_registrations:
                continue  # the registration's own row is written below
            if device.control_entity and device.control_entity in service_entities:
                continue  # one switch, one row — the registration's
            if self._is_direct_twin(device, direct_entities, appliance_devices):
                continue  # (#1409) one appliance, the heat pump's own row

            # Build device info dict compatible with LoadManagementCoordinator
            device_info = {
                "power_entity": device.power_sensor,
                "energy_entity": device.energy_sensor,
                "switch_entity": None,
                "control": control,
                "friendly_name": device.name,
                "device_type": "ev_charger" if device.is_ev else "individual_device",
                "description": f"Energy Dashboard: {device.name}",
                "source": "unified_registry",
                # (#896) WATTS, and the RATING — the same accessor the Control
                # card reads, so the shedder's estimate of what a switch
                # would free is the number the user sees. The live sensor
                # tick that sat here read 0 W for a load that is off and 0 W
                # forever for an energy-only load.
                "power_rating": self._rated_power_for(device_id, device.power_sensor),
                "is_available": True,
                "priority": device.priority,
                "is_critical": device.is_critical,
                "host_guard": device.host_guard,
                # (#780) the registry derives both axes; LoadManagement reads
                # them rather than keeping its own idea of either. The mixed
                # key is still written, derived, for readers on the old name.
                "has_control_handle": device.has_control_handle,
                "user_hands_off": device.user_hands_off,
                "is_controllable": device.is_controllable,
                "is_ev": device.is_ev,
                # (#895) the same default the surplus side applies — the
                # shedder used to carry its own "peak_only" literal here.
                "control_mode": self.control_mode_for(device.device_id),
                # (#1419) did the user pick this mode? Off by default reads
                # "Not controlled — turn on" on the card.
                "mode_chosen": device.device_id in getattr(self, "_user_control_modes", ()),
                # (#649) Is this device driven by the surplus controller? Only
                # then may load_management stand down from shedding it — a
                # surplus-mode device with no live controller object (e.g. a
                # service-control type, which _sync_to_surplus_controller
                # skips) would otherwise be shed by nobody. This sync runs
                # right after _sync_to_surplus_controller, so the lookup sees
                # this cycle's registrations.
                "surplus_managed": self._surplus_controller is not None
                and self._surplus_controller.get_device(device.device_id) is not None,
                # (#1048) the phase guard sheds a phase's own loads first
                "phase": self.phase_for(device.device_id),
            }

            # Backwards-compatible switch_entity
            if control and control.get("type") == "switch":
                device_info["switch_entity"] = control.get("entity")

            self._load_manager._devices[device_id] = device_info
            written.add(device_id)

        for did, spec in self._service_registrations.items():
            if is_security_entity(self.hass, spec.get("entity_id"), chosen=True):
                continue   # (#1419) never a load; named in a Repair at boot
            self._load_manager._devices[did] = self._service_lm_row(did, spec)
            written.add(did)

        # Keep exactly two things: what this pass wrote (ED rows and service
        # registrations) and the per-charger EV rows. Everything else in
        # LoadManagement's dict is stale — including a row this registry
        # derived on an EARLIER pass and folded on this one.
        #
        # (#1419) "Per-charger EV row" was tested by its ``load_device_``
        # prefix (#436). The old pattern discovery used the same prefix, so
        # every row it saved was kept too: a camera's "enabled" switch, a
        # bedroom plug — not on the Devices card, no Mode, no critical flag,
        # and shed at night. #779 and #781 removed two kinds of them; the
        # rest stayed. The charger row is the one with the charger's type.
        # A row removed here while SEM holds it off is put back from the
        # shed ledger by LoadManagement's next clean-up, not left off.
        old_ids = [
            did for did, info in list(self._load_manager._devices.items())
            if did not in written
            # (#436) per-charger EV rows are registered by __init__.py, not here
            and not is_charger_load_row(did, info)
        ]
        for did in old_ids:
            del self._load_manager._devices[did]
            _LOGGER.debug("Removed old device from load manager: %s", did)

        # (#748) DATA-LAYER charger-duplicate reconcile — the twin of the #700
        # display fold. #700 suppressed the duplicate only in
        # get_devices_for_sensor (the card payload); it never removed the row
        # from LoadManagement._devices, and _sync_to_load_manager's prune above
        # spared every ``load_device_*`` key (#436; since #1419 only a
        # charger's) — so a persisted smart-switch row (``load_device_<slug>``) that shares the
        # charger's stop switch, and any ED row re-added just above that names a
        # charger entity, survived here: controllable, sheddable, acting on the
        # charger behind the EV controller's back. Drop them now, at the
        # registry (identity) level — the authoritative per-charger rows
        # (``load_device_<charger_id>``) are kept.
        charger_pruned = self._prune_charger_duplicate_lm_rows()

        # (#779, #781) Two prunes stood here: a pattern row that shared an
        # Energy Dashboard device's switch, and one whose switch was a device
        # setting. (#1419) The keep rule above now drops every pattern row,
        # so both are gone.

        _LOGGER.info(
            "Synced %d devices to LoadManagement", len(self._devices)
        )
        # (#744) A stale row removed above is also a change the caller must
        # persist — otherwise LoadManagement's own store reloads it at the next
        # restart and the row is back. Two independent reasons to persist,
        # and they compose: a charger twin folded, or a row the registry no
        # longer derives (#1419: a pattern row among them). Either one means
        # the store is now behind the roster.
        return charger_pruned or bool(old_ids)

    async def _reconcile_charger_dups_and_persist(self) -> None:
        """(#748) Drop charger-duplicate LoadManagement rows and de-persist if
        anything changed. Idempotent — safe to call more than once per refresh.
        Never raises: a persist hiccup must not break device discovery."""
        try:
            if self._prune_charger_duplicate_lm_rows() and self._load_manager:
                await self._load_manager._save_device_configuration()
        except Exception as e:  # never let a persist hiccup break discovery
            _LOGGER.debug("#748 charger-dup reconcile/persist failed: %s", e)

    def _prune_charger_duplicate_lm_rows(self) -> bool:
        """(#748) Remove LoadManagement rows whose power / control / energy
        entity belongs to a configured charger — the data-layer version of the
        #700 identity fold. Everything that shares a charger's declared entity
        is a duplicate of that charger and is deleted; the authoritative
        per-charger rows (``load_device_<charger_id>``) ARE the chargers and are
        kept. Returns True if it removed anything, so the caller can de-persist.
        Never raises: a bad row must not break the device sync."""
        lm = self._load_manager
        if not lm or not self._ev_charger_rows:
            return False
        # Fail SAFE, not open: if any charger row lacks an id we cannot build
        # the protected authoritative set for it, and pruning could then delete
        # that charger's own load row (it names charger entities by design). A
        # populated row always carries an id (``_charger_priority_rows`` sets
        # it); a missing one is a bug upstream — prune nothing rather than risk
        # shedding the authoritative charger.
        if any(not c.get("id") for c in self._ev_charger_rows):
            _LOGGER.debug(
                "#748 skipping charger-dup prune: a charger row has no id")
            return False
        charger_entities = self._configured_charger_entities()
        # The authoritative rows: one per configured charger, keyed by its id
        # (register_ev_charger → ``load_device_<charger_id>``). These name a
        # charger entity BY DESIGN (their own current/power entity) and must
        # never be pruned as duplicates of themselves.
        authoritative = {
            f"load_device_{c.get('id')}" for c in self._ev_charger_rows
        }
        removed: List[str] = []
        for did, info in list(getattr(lm, "_devices", {}).items()):
            if did in authoritative:
                continue
            control = info.get("control") or {}
            # Direct entity-string identity: any entity the row names that the
            # charger declares (power sensor, stop switch, current number,
            # status sensor, control/service).
            string_candidates = [
                info.get("power_entity"),
                info.get("switch_entity"),
                info.get("energy_entity"),
                control.get("entity"),
                control.get("service"),
            ]
            # Registry-device identity (same HA device as the charger): kept
            # NARROW — only the power / energy sensors, exactly like the #700
            # display fold. A shared-device match on an arbitrary control/switch
            # entity would be broader than the card path and could catch a
            # co-located but separate load; the string match above already
            # covers a switch/number that IS a charger entity.
            device_candidates = [
                info.get("power_entity"),
                info.get("energy_entity"),
            ]
            hit = any(e and e in charger_entities for e in string_candidates) or any(
                self._same_registry_device_as_charger(e)
                for e in device_candidates if e
            )
            if hit:
                removed.append(did)
        for did in removed:
            try:
                del lm._devices[did]
            except KeyError:  # pragma: no cover - defensive
                continue
            _LOGGER.info(
                "#748 dropped charger-duplicate load row %s "
                "(shares a configured charger's entity)", did,
            )
        return bool(removed)

    def knows_device(self, device_id: str) -> bool:
        """(#913 follow-up) Is ``device_id`` a device this install has — live
        now, or persisted and merely not built yet?

        The goal, mode and flag stores are keyed by whatever id they are
        handed, which is the right shape for a device that is ABOUT TO
        register (a service-registered load can arrive after its goal) and
        the wrong answer for a typo, a renamed entity or a card row that no
        longer exists: the service returned 200 and stored a value nothing
        would ever read — the #462 silent-no-op class, seen on .175 when a
        hot-water goal was accepted on a rig with no hot-water device.

        Known means: live in the surplus controller; a persisted service
        registration; or any row the Control card would show (Energy
        Dashboard devices, charger rows, the battery row) — the card's own
        payload is the authoritative "what exists here".
        """
        if not device_id:
            return False
        sc = getattr(self, "_surplus_controller", None)
        if sc is not None and getattr(sc, "get_device", None) is not None:
            if sc.get_device(device_id) is not None:
                return True
        if device_id in (getattr(self, "_service_registrations", None) or {}):
            return True
        try:
            return device_id in self.get_devices_for_sensor()
        except Exception:  # noqa: BLE001 — an unbuildable payload is "unknown", not a crash
            return False

    def get_devices_for_sensor(self) -> Dict[str, Dict[str, Any]]:
        """Return dict formatted for the controllable_devices_count sensor attributes."""
        result = {}
        # (#559) Entities that an explicit register_surplus_device call owns.
        # An auto-discovered ED device for the SAME switch must not shadow that
        # registration — otherwise the card showed the live sensor (0 W while
        # the load is off) instead of the user's rated_power, and the explicit
        # entry was skipped as a duplicate id. Suppress the auto-discovered row;
        # the authoritative service registration is added below with its
        # rated_power / priority / mode.
        service_entities = {
            spec.get("entity_id")
            for spec in self._service_registrations.values()
            if spec.get("entity_id")
        }
        # (#576 P2.1) When chargers are configured, they are the authoritative
        # source of EV rows (emitted below by control id). Suppress the ED
        # ``is_ev`` naming-guess rows so a charger never appears twice — root
        # cause of the drag-writes-a-dead-key split (card row id != control id).
        chargers_configured = bool(self._ev_charger_rows)
        charger_entities = self._configured_charger_entities()
        # (#615) Entities claimed by a directly-registered heat pump / hot
        # water / climate device. An ED individual-device row for the SAME
        # physical appliance is suppressed so it never appears twice.
        direct_entities = self._direct_registration_entities()
        # (#1409) …or whose sensors sit on that appliance's own HA device.
        appliance_devices = self._direct_appliance_devices()
        for device in self._devices:
            did = device.device_id
            if device.control_entity and device.control_entity in service_entities:
                continue
            # (#700) Identity-based charger dedup. The old gate required the
            # ED row's ``is_ev`` flag — an English-only name-pattern guess
            # ("ev", "charger", "wallbox", …), so a Swedish "Billaddare" row
            # for the SAME Garo the user configured as a charger survived
            # and Load Management showed the charger twice. Names can't
            # cover languages; identity can: the ED row is suppressed when
            # its power/energy sensor IS a configured charger's entity or
            # lives on the same HA registry device as one (any entity on
            # the charger's own device is charger telemetry).
            same_charger = self._is_charger_duplicate(device, charger_entities)
            if same_charger or (device.is_ev and chargers_configured):
                continue
            # (#615) SAME physical appliance already owned by a direct heat
            # pump / hot water registration (deduped on the shared entity, not
            # the id — the ED id ``energy_dashboard_<slug>`` differs from the
            # control id ``heat_pump``/``hot_water``). Drop the ED row; the
            # authoritative control-id row is emitted below. (#1409) Same
            # appliance by its own HA device too, not only a shared entity.
            if self._is_direct_twin(device, direct_entities, appliance_devices):
                continue
            # Get live power reading
            current_power = 0.0
            if device.power_sensor:
                state = self.hass.states.get(device.power_sensor)
                if state and state.state not in ("unknown", "unavailable"):
                    try:
                        current_power = finite_float(state.state)
                    except (ValueError, TypeError):
                        pass
            # (#745) On/off must prefer the device's OWN control-entity state.
            # A switch/light idling below its power sensor's reporting floor
            # still reads 0 W here, so a device that is genuinely ON showed
            # "Off". load_management already reads the switch (via
            # get_device_current_state); this card payload had diverged to
            # power-only — the two on/off predicates drifted. Route both through
            # resolve_load_is_on so a known switch is authoritative and only a
            # controlless/number/unavailable row falls back to power.
            is_on = resolve_load_is_on(
                self.hass, device.control_entity, current_power)

            result[did] = {
                "name": device.name,
                "priority": device.priority,
                # (#780) capability and the user's opt-out, separately — the
                # card's toggle drives the second one, never the first.
                "has_control_handle": device.has_control_handle,
                "user_hands_off": device.user_hands_off,
                "is_controllable": device.is_controllable,
                "is_critical": device.is_critical,
                "host_guard": device.host_guard,
                # (#559) rated_power, not the raw live sensor: the live
                # ControllableDevice carries a self-calibrating rated_power
                # (snapped to the real draw when the load runs), so an OFF
                # device shows its rated power instead of a bare 0 W. Falls
                # back to the live sensor when no device is registered yet.
                "power_rating": self._rated_power_for(did, device.power_sensor),
                "rating_measured": self._rating_measured_for(did),
                "power_entity": device.power_sensor,
                "energy_sensor": device.energy_sensor,
                "switch_entity": device.control_entity,
                "is_available": True,
                "is_on": is_on,
                # (#829) coarse fallback only — cards read live W from power_entity
                "current_power": self._coarse_w(current_power),
                "device_type": "ev_charger" if device.is_ev else "individual_device",
                "has_manual_mapping": device.has_manual_mapping,
                "control": device.control,
                "control_mode": self.control_mode_for(did),
                # (#1419) did the user pick this mode? Off by default reads
                # "Not controlled — turn on" on the card.
                "mode_chosen": did in getattr(self, "_user_control_modes", ()),
                # (#122/#576) the "Requires" link — read from the persistent
                # store so it both survives rebuilds AND shows on the card
                # (pre-fix it was never emitted, so the card couldn't display it).
                "depends_on": self._dependency_overrides.get(did, []),
                # (arc Phase 3) is it on because SEM turned it on, or externally?
                "sem_owned": bool(getattr(
                    self._surplus_controller.get_device(did), "_sem_owned", False)),
                **self._goal_payload(did),
            }

        # (#559) service-registered devices — pre-fix they never appeared
        # on the Control tab at all.
        for did, spec in self._service_registrations.items():
            if is_security_entity(self.hass, spec.get("entity_id"), chosen=True):
                continue   # (#1419) a security device is never listed
            if did in result:
                continue
            live = self._surplus_controller.get_device(did)
            is_on = bool(live and live.is_active)
            # WATTS — the card divides by 1000 then formats (ruflo HIGH: was
            # kW here, so a 2 kW draw rendered as "2 W"). Matches the ED rows.
            current_power = round(live.get_current_consumption()) if is_on and live else 0.0
            result[did] = {
                "name": self.name_for(did, spec.get("name", did)),
                # (#890) the one axis, not the spec — a drag must show here
                "priority": self._service_device_priority(did, spec),
                # (#780) an explicit registration IS the control handle.
                "has_control_handle": True,
                "user_hands_off": False,
                "is_controllable": True,
                "is_critical": False,
                # (#744) the same accessor the ED rows use: the live device's
                # self-calibrated rating first, the sensor second. Reading the
                # spec kept a service-registered 8 W load at "~1.0 kW" on the
                # card forever, even once it had measured itself.
                "power_rating": self._rated_power_for(
                    did, spec.get("power_entity_id")),
                "rating_measured": self._rating_measured_for(did),
                "power_entity": spec.get("power_entity_id"),
                # the service accepts energy_entity_id (#600) — emit it
                # instead of a hardcoded None, else registering a device that
                # HAD an auto-discovered energy counter silently drops it from
                # the row (caught live on PROD: an ED device re-registered by
                # service lost sensor.<shelly>_energy).
                "energy_sensor": spec.get("energy_entity_id"),
                "switch_entity": spec.get("entity_id"),
                "is_available": True,
                "is_on": is_on,
                "current_power": self._coarse_w(current_power),
                # (#788) the kind the CALLER passed, which
                # ``async_register_service_device`` normalised into the stored
                # spec — not a literal. The literal threw it away, and the
                # card's icon map knows ``climate``/``heat_pump`` but not
                # ``service_device``, so every service-registered device fell
                # through to the generic plug: a working second heat pump
                # rendered as an anonymous socket and read as "not added"
                # (#685). The sibling row for DIRECTLY registered surplus
                # devices, ``_surplus_device_row``, always read the real type;
                # these two were written to mirror each other and drifted.
                # The old literal stays as the fallback so a registration
                # persisted before the kind was stored keeps a usable value
                # instead of becoming None.
                "device_type": spec.get("device_type") or "service_device",
                "has_manual_mapping": False,
                "control": {"type": "switch", "entity": spec.get("entity_id")},
                "control_mode": spec.get("control_mode", "surplus"),
                # (arc Phase 3) is it on because SEM turned it on, or externally?
                "sem_owned": bool(getattr(live, "_sem_owned", False)),
                **self._goal_payload(did),
            }

        # (#576) surplus-controller devices registered DIRECTLY (heat pump,
        # hot water, climate — not via the ED list or a service call) — emit
        # them so they're draggable too. Dedup by id: skip anything already
        # surfaced above (ED / service rows), so a device never appears twice.
        for did, dev in getattr(self._surplus_controller, "_devices", {}).items():
            if did in result or getattr(dev, "is_ev", False):
                continue
            result[did] = self._surplus_device_row(did, dev)

        # (#576 P2.1) configured EV chargers — first-class rows keyed by their
        # CONTROL id, sourced from the coordinator (not the ED is_ev guess).
        for charger in self._ev_charger_rows:
            cid = charger.get("id")
            if cid:
                result[cid] = self._ev_charger_row(charger)

        # (#602/#576) heat-pump / hot-water controllers are ALREADY surfaced as
        # first-class draggable rows by the direct-registration loop above
        # (``_surplus_device_row``), keyed by their control id with a
        # ``priority_for`` drag position — so their surplus priority is the list
        # slot, not a standalone ``heat_pump_priority`` / ``hot_water_priority``
        # knob. No separate emit path needed (a parallel one was dead code).

        # (#1321) a load's active one-off ("run now" / "not now") and its
        # end, so the card can say "Boost until 14:30" and offer Back.
        # Absent = none. The surplus walk holds what it acts on this cycle.
        _status = getattr(self._surplus_controller, "load_override_status", None)
        if callable(_status):
            for did, row in result.items():
                try:
                    ov = _status(did)
                except Exception:  # noqa: BLE001 — a row never fails the map
                    ov = None
                if isinstance(ov, dict):
                    row["override"] = {"action": ov.get("action"),
                                       "until": ov.get("until")}

        # (#576) the home battery — a draggable sink in the same priority list.
        # Loads ABOVE it reclaim the power that would charge the battery; loads
        # BELOW it yield. It's a passive device (no on/off, no mode): its only
        # control is its position, so the card renders just the drag handle,
        # name and priority. Live SOC / charge power come from the SEM sensors.
        # Only shown when the install actually has a battery.
        if self._has_battery:
            result[self._battery_device_id()] = self._battery_device_row()
        return result

    def _battery_device_id(self) -> str:
        from ..const import BATTERY_SURPLUS_DEVICE_ID
        return BATTERY_SURPLUS_DEVICE_ID

    def priority_for(self, device_id: str, seed: Optional[int] = None) -> int:
        """Authoritative priority for ANY device in the one list (#576 P2.1).

        A drag override always wins; else the caller's per-device ``seed``
        (e.g. config ``ev_surplus_priority`` for a charger, the ED position
        for a load, ``DEFAULT_BATTERY_SURPLUS_PRIORITY`` for the battery);
        else a large default that sinks unknown devices to the bottom.

        This is the SINGLE priority axis — loads, the battery, AND every EV
        charger read their slot from here, so the drag list is the one control.
        ``ev_surplus_priority`` is now just the boot seed for a charger's slot;
        the separate ``ev_shed_priority`` knob was removed (shed = reverse walk).
        """
        if device_id in self._priority_overrides:
            return int(self._priority_overrides[device_id])
        if seed is not None:
            return int(seed)
        return 999

    def battery_surplus_priority(self) -> int:
        """The battery's position in the surplus priority walk (drag-set)."""
        from ..const import (
            BATTERY_SURPLUS_DEVICE_ID, DEFAULT_BATTERY_SURPLUS_PRIORITY,
        )
        return self.priority_for(
            BATTERY_SURPLUS_DEVICE_ID, seed=DEFAULT_BATTERY_SURPLUS_PRIORITY)

    def _battery_device_row(self) -> Dict[str, Any]:
        def _num(entity: str) -> float | None:
            st = self.hass.states.get(entity)
            if st and st.state not in ("unknown", "unavailable"):
                try:
                    return finite_float(st.state)
                except (ValueError, TypeError):
                    return None
            return None
        charge_w = _num("sensor.sem_battery_charge_power") or 0.0
        soc = _num("sensor.sem_battery_soc")   # None when momentarily unavailable
        # (#587) the synthetic battery row name is localized to the server
        # language — RienduPre saw a hardcoded English "Home battery" tile.
        from ..utils.translate import get_text
        return {
            "name": get_text(self.hass, "home_battery", "Home battery"),
            "priority": self.battery_surplus_priority(),
            # (#780) the battery has no on/off handle on this list — it
            # participates by POSITION, not by being switched.
            "has_control_handle": False,
            "user_hands_off": False,
            "is_controllable": False,
            "is_critical": False,
            "power_rating": round(charge_w),
            "power_entity": "sensor.sem_battery_charge_power",
            "energy_sensor": None,
            "switch_entity": None,
            "is_available": True,
            "is_on": charge_w > 0,          # "on" = currently charging
            # WATTS — the card divides by 1000 then formats. Emitting kW here
            # showed a 2 kW charge as "2 W" (ruflo HIGH; matches the ED rows).
            "current_power": self._coarse_w(charge_w),
            "device_type": "battery",
            "has_manual_mapping": False,
            "control": {"type": "none"},
            "control_mode": "surplus",      # participates by position, no toggle
            "sem_owned": False,
            "soc": round(soc, 1) if soc is not None else None,
        }

    def _surplus_device_row(self, did: str, dev: Any) -> Dict[str, Any]:
        """(#576) Priority-list payload for a directly-registered surplus
        device (heat pump / hot water / climate), keyed by its id, with its
        drag-set (or config-seeded) priority so it's positionable like the
        loads, EV and battery."""
        is_on = bool(getattr(dev, "is_active", False))
        current_w = 0.0
        if is_on and hasattr(dev, "get_current_consumption"):
            try:
                current_w = float(dev.get_current_consumption() or 0.0)
            except (TypeError, ValueError):
                current_w = 0.0
        dtype = getattr(getattr(dev, "device_type", None), "value", None) or "individual_device"
        # (#602/#576) the heat-pump / hot-water controllers register as a
        # generic ``setpoint`` device_type — override to their control id so the
        # priority card renders the right glyph (mdi:heat-pump / mdi:water-boiler)
        # instead of the generic plug. They're the same ONE-list draggable row.
        if did in ("heat_pump", "hot_water"):
            dtype = did
        mode = getattr(getattr(dev, "control_mode", None), "value", None) or "surplus"
        return {
            "name": getattr(dev, "name", did),
            "priority": self.priority_for(
                did, seed=int(getattr(dev, "priority", 5) or 5)),
            # (#780) a live surplus device is the handle.
            "has_control_handle": True,
            "user_hands_off": False,
            "is_controllable": True,
            "is_critical": False,
            "power_rating": round(float(getattr(dev, "rated_power", 0) or 0)),
            "rating_measured": bool(getattr(dev, "rated_power_measured", True)),
            "power_entity": getattr(dev, "power_entity_id", None),
            # (#600) surface the companion energy counter if the controller has
            # one, so the card can show derived power for a power-sensor-less HP.
            "energy_sensor": getattr(dev, "energy_entity_id", None),
            "switch_entity": getattr(dev, "entity_id", None),
            "is_available": True,
            "is_on": is_on,
            # WATTS (ruflo HIGH — the card divides by 1000; kW here showed
            # milliwatts). Matches the battery / ED rows.
            "current_power": self._coarse_w(current_w),
            "device_type": dtype,
            "has_manual_mapping": False,
            "control": {"type": "surplus"},
            "control_mode": mode,
            "sem_owned": bool(getattr(dev, "_sem_owned", False)),
            # (#620) goals + progress so directly-registered surplus devices
            # (heat pump / hot water / climate) expose the min/max/battery
            # controls on the card, same as the load rows.
            **self._goal_payload(did),
        }

    def _service_device_priority(self, device_id: str, spec: Dict[str, Any]) -> int:
        """(#890) The slot of a service-registered device: the one axis,
        seeded by the priority the ``register_surplus_device`` call gave.

        Every reader of a service device's priority — the live object at
        registration and at boot, the card payload — goes through here, so
        a drag override reaches all of them or none. Before this the spec
        was read directly in three places and the override in none."""
        return self.priority_for(
            device_id, seed=int(spec.get("priority", 5) or 5))

    def _service_lm_row(self, device_id: str, spec: Dict[str, Any]) -> Dict[str, Any]:
        """(#896) The load-manager row of a service-registered device — the
        same axes the ED rows carry, read from the same resolvers (mode,
        priority, rating), so the shedder's roster matches the card's."""
        entity = spec.get("entity_id") or None
        _crit, _host = self._critical_for(
            device_id, self.name_for(device_id, spec.get("name", device_id)),
            entity, spec.get("power_entity_id"))
        live = (
            self._surplus_controller.get_device(device_id)
            if self._surplus_controller is not None else None
        )
        return {
            "power_entity": spec.get("power_entity_id"),
            "energy_entity": spec.get("energy_entity_id"),
            "switch_entity": entity,
            "control": {"type": "switch", "entity": entity} if entity else None,
            "friendly_name": self.name_for(device_id, spec.get("name", device_id)),
            "device_type": "individual_device",
            "description": f"Registered device: {spec.get('name', device_id)}",
            "source": "service_registration",
            "power_rating": self._rated_power_for(device_id, spec.get("power_entity_id")),
            "is_available": True,
            "priority": self._service_device_priority(device_id, spec),
            "is_critical": _crit,
            "host_guard": _host,
            # (#780) an explicit registration IS the control handle.
            "has_control_handle": entity is not None,
            "user_hands_off": False,
            "is_controllable": entity is not None,
            "is_ev": False,
            "control_mode": self.control_mode_for(device_id),
            # (#1419) did the user pick this mode? Off by default reads
            # "Not controlled — turn on" on the card.
            "mode_chosen": device_id in getattr(self, "_user_control_modes", ()),
            # (#649) as the ED rows: a live controller object exists. Whether
            # it sheds the load is the mode's question (surplus → the surplus
            # controller's; peak_only → this row is the shedder's).
            "surplus_managed": live is not None,
            # (#1048) as the ED rows
            "phase": self.phase_for(device_id),
        }

    def refresh_direct_device_overrides(self) -> None:
        """(#576) Make the override stores authoritative for every surplus
        device the ED rebuild does not re-create — heat pump / hot water /
        climate registered straight into the controller AND (#890)
        service-registered devices, which the sync deliberately leaves alone
        (ownership by construction, #559) and which therefore had no other
        path from a store to the live object. ED rows get theirs from the
        rebuild, chargers from the coordinator's own refresh.

        (#914) Renamed from ``refresh_direct_device_priorities`` because it
        now carries the GOALS too. The anti-cycle windows a user set on the
        hot-water row were stored, published back to the card, and never
        re-applied to the live object after a restart — the drag priority
        had this seam and the goals did not. ``_apply_goals`` is idempotent
        (returns early with nothing stored; writes only keys present), so
        this costs nothing on an install with no goal set.
        """
        for did, dev in getattr(self._surplus_controller, "_devices", {}).items():
            if did.startswith("energy_dashboard_") or getattr(dev, "is_ev", False):
                continue
            dev.priority = self.priority_for(
                did, seed=int(getattr(dev, "priority", 5) or 5))
            self._apply_goals(dev)
            self._apply_saved_mode(did, dev)

    def _apply_saved_mode(self, did: str, dev: Any) -> None:
        """(#1119) A heat pump / boiler / climate is built in Solar mode on
        every start; the mode the user picked must come back with it. A
        service device carries its own mode in its spec (applied at build).

        Applied when the user set it, or when it is not the value the #805
        freeze writes for every known id — "off" or "surplus" can only be
        the user's. A frozen "peak_only" is left alone: on these devices the
        default was always Solar.
        """
        if did in getattr(self, "_service_registrations", {}):
            return
        stored = getattr(self, "_control_mode_overrides", {}).get(did)
        if stored is None:
            return
        if (did not in getattr(self, "_user_control_modes", set())
                and stored == LEGACY_DISCOVERED_CONTROL_MODE):
            return
        from ..devices.base import DeviceControlMode
        try:
            mode = DeviceControlMode(stored)
        except ValueError:
            return
        if getattr(dev, "control_mode", None) is not mode:
            dev.control_mode = mode

    def set_ev_chargers(self, chargers: List[Dict[str, Any]]) -> None:
        """(#576 P2.1) The coordinator hands its configured chargers here each
        cycle, so each appears in the ONE priority list keyed by its CONTROL id.

        Each dict: ``{id, name, priority_seed, power_entity, current_power_w,
        is_on, max_power_w, connected}``. This is the single authoritative
        source for the EV rows — the ED ``is_ev`` naming guess is suppressed
        in :meth:`get_devices_for_sensor` while any charger is configured.
        """
        self._ev_charger_rows = list(chargers or [])
        # (#748 seam) This is the moment SEM LEARNS which entities belong to a
        # charger — and the registry's first sync happens before it, at
        # async_initialize, when the coordinator has not handed a roster over
        # yet. Without this the fold in _sync_to_surplus_controller has nothing
        # to match on that first pass, and a duplicate sits registered and
        # controllable until the 35 s re-discovery: a window on every restart
        # in which load management can reach the charger's own stop switch.
        # Re-check the surplus roster when the charger identity set actually
        # CHANGES — not on each of the 8640 daily cycles handing over the same
        # list.
        try:
            entities = self._configured_charger_entities()
            if entities != getattr(self, "_last_charger_entity_set", None):
                self._last_charger_entity_set = set(entities)
                self._drop_charger_duplicate_surplus_devices(entities)
        except Exception as e:  # noqa: BLE001 — never break the cycle handover
            _LOGGER.debug("#748 charger-roster resync skipped: %s", e)

    def _drop_charger_duplicate_surplus_devices(self, charger_entities: set[str]) -> None:
        """(#748 seam) Unregister any ALREADY-registered surplus device that the
        current charger roster now identifies as the charger itself.

        Only ever removes; re-adding is :meth:`_sync_to_surplus_controller`'s
        job. Service-registered devices are left alone — the user named those
        explicitly, and ownership-by-construction is what #559 established."""
        if not charger_entities:
            return
        for device in list(self._devices):
            did = device.device_id
            if did in self._service_registrations:
                continue
            if did not in self._surplus_controller._devices:
                continue
            if not self._is_charger_duplicate(device, charger_entities):
                continue
            self._surplus_controller.unregister_device(did)
            _LOGGER.info(
                "#748 unregistered surplus device %s — the charger roster "
                "identifies it as a configured charger's own entity", did,
            )

    # (#748) Every row key a configured charger may carry that names a HA
    # entity BELONGING to the physical charger — not just its power sensor.
    # A charger is identified by ANY of these; an ED row or a discovered
    # switch that names one of them is the same physical charger and must
    # fold. #700's fold looked only at ``power_entity`` and so missed
    # "Billaddare", whose control entity is the charger's start/stop switch.
    _CHARGER_ENTITY_KEYS = (
        "power_entity",
        "control_entity",
        "current_entity",
        "current_sensor_entity",
        "status_entity",
        "start_stop_entity",
        "charge_mode_entity",
        "service_entity",
    )

    def _is_charger_duplicate(self, device: UnifiedDevice, charger_entities: set[str]) -> bool:
        """(#700/#748) Is this discovered row the same physical thing as a
        configured charger?

        ONE predicate, used everywhere a roster is built — the card payload,
        the surplus roster (and through it the #638 planner). #700 lived only
        in the card, which is why the duplicate stayed controllable; keeping
        the rule in a single place is what stops the next roster from drifting
        out of agreement with the other two.

        Identity, never names: the row's power / energy sensor or its CONTROL
        entity IS one the charger declares, or its telemetry sits on the same
        HA registry device as the charger's. The registry-device fallback stays
        narrow (power/energy only, never an arbitrary control entity) so a
        co-located but genuinely separate load isn't swept up."""
        if not charger_entities and not self._ev_charger_rows:
            return False
        return bool(
            (device.power_sensor and device.power_sensor in charger_entities)
            # (#748) an ED / manually-mapped row whose CONTROL entity is the
            # charger's own stop switch / current number is the same physical
            # charger — the exact "Billaddare" miss #700 left.
            or (device.control_entity and device.control_entity in charger_entities)
            or (device.energy_sensor and device.energy_sensor in charger_entities)
            or self._same_registry_device_as_charger(device.power_sensor)
            or self._same_registry_device_as_charger(device.energy_sensor)
        )

    def _configured_charger_entities(self) -> set[str]:
        """(#576/#700/#748) EVERY HA entity a configured charger declares —
        power sensor, start/stop switch, current-limit number, status sensor,
        charge-mode select and control/service entities. A charger is
        identified by ANY of these, not only its power sensor: an ED row or a
        discovered switch naming the charger's *stop* control is the same
        physical charger and must fold, exactly as one naming its power sensor
        does. Used both to suppress the ED duplicate row (card) and, at the
        data layer, to keep the charger's own entities out of load discovery.

        Only populated for the keys the coordinator plumbs into the charger
        rows (``_charger_priority_rows``, #748) — a legacy row that carries
        only ``power_entity`` degrades to the old power-only behaviour, never
        an error."""
        entities: set[str] = set()
        for c in self._ev_charger_rows:
            for key in self._CHARGER_ENTITY_KEYS:
                ent = c.get(key)
                if ent:
                    entities.add(ent)
        return entities

    def _same_registry_device_as_charger(self, entity_id: str | None) -> bool:
        """(#700) Does ``entity_id`` live on the same HA registry device as a
        configured charger's power entity? The identity test behind the ED
        duplicate-row suppression — an ED row pointing at the charger's own
        energy counter shares its device even when no entity string matches
        and the English name-pattern ``is_ev`` guess fails ("Billaddare").
        Defensive throughout: an unanswerable registry reads as "no match",
        never as a crash in the discovery path.
        """
        if not entity_id or not self._ev_charger_rows:
            return False
        try:
            from homeassistant.helpers import entity_registry as er
            reg = er.async_get(self.hass)
            ent = reg.async_get(entity_id)
            did = getattr(ent, "device_id", None)
            if not isinstance(did, str):
                return False
            for c in self._ev_charger_rows:
                pe = c.get("power_entity")
                if not pe:
                    continue
                pent = reg.async_get(pe)
                if getattr(pent, "device_id", None) == did:
                    return True
        except Exception:
            return False
        return False

    def _direct_registration_entities(self) -> set[str]:
        """(#615) Entities OWNED by a directly-registered surplus device
        (heat pump / hot water / climate — registered straight into the
        controller, not via the ED list). These are authoritative rows,
        emitted below by their control id. An ED ``individual device`` that
        the user *also* added to HA's Energy Dashboard for the SAME physical
        appliance (its power/energy counter) would otherwise appear a SECOND
        time — because the ED row's id (``energy_dashboard_<slug>``) differs
        from the control id (``heat_pump``/``hot_water``), so the id-keyed
        dedup can't see it (issue #615: heat pump "twice in overview").

        Same class as the #559 service-registration and #576 charger
        suppressions: dedup on the SHARED ENTITY, not the id. Returns the set
        of power/energy/switch entities the direct registrations claim; an ED
        row referencing any of them is suppressed in favour of the
        authoritative control-id row.
        """
        reserved: set[str] = set()
        for dev in self._direct_registrations():
            # (#1409) the climate entity and SG-Ready contacts too: a row
            # controlling one of them is the pump
            for attr in ("power_entity_id", "energy_entity_id", "entity_id",
                         "climate_entity_id", "relay1_entity_id",
                         "relay2_entity_id"):
                ent = getattr(dev, attr, None)
                if ent:
                    reserved.add(ent)
        return reserved

    def _direct_registrations(self) -> List[Any]:
        """(#615) The live surplus devices registered DIRECTLY — heat pump,
        hot water, climate. ED-synced rows live in the same dict (id
        ``energy_dashboard_*``) — they ARE the ED devices, so skip them. EV
        chargers have their own fold; service registrations theirs (#559)."""
        out = []
        for did, dev in getattr(
            self._surplus_controller, "_devices", {}
        ).items():
            if did.startswith("energy_dashboard_") or getattr(dev, "is_ev", False):
                continue
            if did in self._service_registrations:
                continue
            out.append(dev)
        return out

    # (#1409) An entity of these domains IS the appliance — never a meter
    # beside it, never a relay that also switches something else.
    _APPLIANCE_DOMAINS = ("climate", "water_heater")

    def _direct_appliance_devices(self) -> set[str]:
        """(#1409) The HA registry devices that ARE a directly registered
        appliance: the device holding its climate / water_heater entity.

        #615 folded an ED row only when it named the SAME entity as SEM's heat
        pump. One heat pump's HA device holds the climate system, the power sensor SEM
        reads AND the energy counter the user put in the Energy settings —
        three entity ids, one heat pump, listed twice. The device of the
        climate entity is the identity, as the charger's own device is for
        #700.

        Only an appliance entity names the device, never a power sensor or a
        switch: a three-channel meter measuring the heat pump on one channel and a
        dryer on another is one HA device too, and the dryer is its own load.
        And only the device's OWN appliance entity: HA links a helper (a
        generic thermostat) to the device of the switch it drives, so a
        climate entity from another integration names nothing.

        A registration with no power or energy sensor names no device: its
        row has no reading, and the twin's would be lost with the fold.
        Defensive: an unanswerable registry reads as "no device"."""
        ents = set()
        for dev in self._direct_registrations():
            if not (getattr(dev, "power_entity_id", None)
                    or getattr(dev, "energy_entity_id", None)):
                continue
            for attr in ("climate_entity_id", "entity_id"):
                ent = getattr(dev, attr, None)
                if (isinstance(ent, str)
                        and ent.split(".", 1)[0] in self._APPLIANCE_DOMAINS):
                    ents.add(ent)
        if not ents:
            return set()
        out: set[str] = set()
        try:
            from homeassistant.helpers import device_registry as dr
            from homeassistant.helpers import entity_registry as er
            reg = er.async_get(self.hass)
            dreg = dr.async_get(self.hass)
            for ent in ents:
                entry = reg.async_get(ent)
                did = getattr(entry, "device_id", None)
                if not isinstance(did, str):
                    continue
                hdev = dreg.async_get(did)
                # HA 2026.10+: one config entry per device; before: primary
                own = getattr(hdev, "config_entry_id", None)
                if not isinstance(own, str):
                    own = getattr(hdev, "primary_config_entry", None)
                if (isinstance(own, str)
                        and getattr(entry, "config_entry_id", None) == own):
                    out.add(did)
        except Exception:  # noqa: BLE001 — no registry answer, no fold
            return set()
        return out

    def _is_direct_twin(self, device: UnifiedDevice, direct_entities: set[str],
                        appliance_devices: set[str]) -> bool:
        """(#615/#1409) Is this ED row the same appliance as a directly
        registered heat pump / hot water / climate device?

        ONE predicate for every roster built from the ED list — the card
        payload and the surplus controller (class 12: #748 had the fold in
        the card only, so the twin stayed controllable). The row names an
        entity the registration owns, or its power / energy sensor sits on
        the appliance's own HA device."""
        if any(e and e in direct_entities for e in (
                device.energy_sensor, device.power_sensor, device.control_entity)):
            return True
        if not appliance_devices:
            return False
        try:
            from homeassistant.helpers import entity_registry as er
            reg = er.async_get(self.hass)
            for ent in (device.power_sensor, device.energy_sensor):
                if not ent:
                    continue
                did = getattr(reg.async_get(ent), "device_id", None)
                if isinstance(did, str) and did in appliance_devices:
                    return True
        except Exception:  # noqa: BLE001 — no registry answer, no fold
            return False
        return False

    def drop_direct_twins(self) -> None:
        """(#1409) Remove an ED twin the rosters already hold.

        The registry syncs at setup BEFORE ``__init__`` builds the heat pump
        and hot water, so that first sync has nothing to fold against and the
        twin sits in the surplus roster AND the load manager (its row saying
        "surplus-managed", stale once it leaves the surplus roster) until the
        35 s re-discovery. Setup calls this once both exist. Only ever
        removes; a row SEM holds shed is put back by the load manager's own
        clean-up. Service registrations are the user's own (#559) and stay."""
        direct_entities = self._direct_registration_entities()
        appliance_devices = self._direct_appliance_devices()
        if not direct_entities and not appliance_devices:
            return
        lm_rows = getattr(self._load_manager, "_devices", None)
        if not isinstance(lm_rows, dict):
            lm_rows = {}
        for device in list(self._devices):
            did = device.device_id
            if did in self._service_registrations:
                continue
            in_surplus = did in self._surplus_controller._devices
            if not (in_surplus or did in lm_rows):
                continue
            if not self._is_direct_twin(device, direct_entities, appliance_devices):
                continue
            if in_surplus:
                self._surplus_controller.unregister_device(did)
            lm_rows.pop(did, None)
            _LOGGER.info(
                "#1409 dropped %s — it is the same appliance as a heat pump "
                "/ hot water SEM controls", did)

    def _ev_charger_row(self, charger: Dict[str, Any]) -> Dict[str, Any]:
        """Build the priority-list payload for one configured charger, keyed
        by its control id, with its drag-set (or seeded) priority."""
        cid = charger["id"]
        power_w = float(charger.get("current_power_w", 0.0) or 0.0)
        return {
            "name": charger.get("name", cid),
            "priority": self.priority_for(
                cid, seed=int(charger.get("priority_seed", 3))),
            # (#780) a configured charger always has a control handle.
            "has_control_handle": True,
            "user_hands_off": False,
            "is_controllable": True,
            "is_critical": False,
            # Rating = the charger's MIN power (min_A × phases × voltage) — the
            # surplus THRESHOLD to start charging, the real analog of a heater's
            # rating (and far more meaningful than the 32A×3φ ~22 kW max, which
            # read as "the EV draws 22 kW"). The card shows the live draw while
            # charging and this threshold when idle. Falls back to the live draw
            # if min isn't available.
            "power_rating": round(float(charger.get("min_power_w", power_w) or power_w)),
            "power_entity": charger.get("power_entity"),
            "energy_sensor": None,
            "switch_entity": None,
            "is_available": True,
            "is_on": bool(charger.get("is_on", False)),
            # WATTS (ruflo HIGH — the card divides by 1000; kW here showed
            # milliwatts). Matches the battery / ED rows.
            "current_power": self._coarse_w(power_w),
            "device_type": "ev_charger",
            "has_manual_mapping": False,
            "control": {"type": "current"},
            "control_mode": "surplus",
            "sem_owned": False,
            "connected": bool(charger.get("connected", False)),
            # (#1048) measured, never set — the card shows it read-only
            "phase": load_phase(charger.get("phase")),
            "phase_measured": bool(charger.get("phase_measured", False)),
            "is_ev": True,
        }

    def _goal_payload(self, device_id: str) -> Dict[str, Any]:
        """Goal config + live progress for the card payload (#559)."""
        goals = self._device_goals.get(device_id, {})
        live: Any
        live = self._surplus_controller.get_device(device_id)
        runtime_min = 0.0
        targets_met = False
        if live is not None:
            runtime_min = getattr(live, "_daily_runtime_accumulated_sec", 0) / 60
            targets_met = bool(getattr(live, "daily_targets_met", False))
        return {
            "goals": {
                "daily_min_runtime_min": goals.get("daily_min_runtime_min", 0),
                "top_up_policy": goals.get("top_up_policy", "solar_only"),
                "stop_entity": goals.get("stop_entity", ""),
                "stop_at": goals.get("stop_at", 0),
                # (#620) the card reads these to pick the mode (solar_only vs
                # solar_battery), draw the Max handle and the overnight toggle.
                "daily_max_runtime_min": goals.get("daily_max_runtime_min", 0),
                "battery_assist_enabled": _goal_bool(goals.get("battery_assist_enabled")),
                "battery_eligible_overnight": _goal_bool(
                    goals.get("battery_eligible_overnight")
                ),
                # (#688) so the card shows the saved anti-cycle values after a
                # reload (None ⇒ the card shows the default placeholder).
                "min_on_time_min": goals.get("min_on_time_min"),
                "min_off_time_min": goals.get("min_off_time_min"),
                # (#914) what the LIVE object is actually holding, in minutes
                # — the only way to see that a stored goal reached the
                # device (it did not, across a restart, until #914). None
                # when there is no live object yet: absent, not zero.
                "min_on_effective_min": (
                    None if live is None or getattr(live, "min_on_seconds", None) is None
                    else round(float(live.min_on_seconds) / 60.0, 1)),
                "min_off_effective_min": (
                    None if live is None or getattr(live, "min_off_seconds", None) is None
                    else round(float(live.min_off_seconds) / 60.0, 1)),
                # (#1341) the user's own name ("" = none) and the name the
                # load has without it — the editor's field and its hint
                "name": self.own_name(device_id),
                "automatic_name": self.automatic_name(device_id),
                # (#1048) the supply phase — the editor's select
                "phase": load_phase(goals.get("phase")),
                # (#1081) the COP curve "°C:COP, …" ("" = none) — only a
                # load with a COP (a heat pump) gets the key at all
                **({"cop_curve": str(goals.get("cop_curve") or "")}
                   if live is not None and hasattr(live, "cop_curve") else {}),
                # (#1081) the COP's source ("" = never chosen) and what the
                # learner has: state, hours, the range, the points
                **({"cop_source": str(goals.get("cop_source") or ""),
                    "cop_learn": getattr(live, "cop_learn_summary", None)}
                   if live is not None and hasattr(live, "cop_source") else {}),
                # (#1021) the Configure-device switch
                "behind_operator_relay": _goal_bool(
                    goals.get("behind_operator_relay")),
                # (#812) the load's own tariff — what the LIVE device holds,
                # so a heat pump's config-seeded tariff shows here too
                **_tariff_payload(live, goals),
                # (#1323) a climate unit's mode — what the user picked, not
                # the season in force. Absent on a load that has no mode.
                **({"hvac_mode": str(live.hvac_setting)}
                   if hasattr(live, "hvac_setting") else {}),
                # (#705) the comfort band — pre-fill for the editor.
                "comfort_entity": goals.get("comfort_entity", ""),
                "comfort_target": goals.get("comfort_target", 0),
                "comfort_offset": goals.get("comfort_offset", 0),
                "comfort_limit": goals.get("comfort_limit", 0),
                # (#1081) the pre-heat tick: present only when ticked, so a
                # device without it publishes what it always did
                **({"preheat": True} if _goal_bool(goals.get("preheat")) else {}),
                # (#1020) the schedule, and whether it is running now
                "schedule_entity": goals.get("schedule_entity", ""),
                "schedule_mode": goals.get("schedule_mode", ""),
                "schedule_active": bool(
                    live is not None
                    and getattr(live, "scheduled_control_mode", lambda: None)()
                    is not None),
            },
            "progress": {
                "runtime_today_min": int(round(runtime_min)),
                "targets_met": targets_met,
            },
            # (#1021) the relay holds it now — the row's chip
            "locked_by_operator": bool(
                live is not None
                and getattr(live, "locked_by_operator", False) is True),
        } | self._comfort_payload(live) | self._intent_payload(device_id) \
          | self._thermometer_proposal_payload(device_id, goals, live)

    #: (#1353) seconds a heater's thermometer proposal is kept before the
    #: crawler looks again (a registry walk is not free; the payload is
    #: built every cycle)
    _THERMO_RESCAN_S = 300

    def _thermometer_proposal_payload(self, device_id: str, goals: Dict[str, Any],
                                      live: Any) -> Dict[str, Any]:
        """(#1353) ``{"thermometer_proposal": {entity_id, name, why}}`` for a
        heater that has no thermometer yet, else ``{}``. The card shows it
        and the user confirms; nothing is bound here."""
        if live is None or not hasattr(live, "comfort_state"):
            return {}
        if goals.get("comfort_entity") or getattr(live, "temperature_entity_id", None):
            return {}
        try:
            if live._comfort_reading() is not None:   # it has its own thermometer
                return {}
        except Exception:  # noqa: BLE001
            return {}
        cache = self.__dict__.setdefault("_thermo_cache", {})
        now = time.monotonic()
        hit = cache.get(device_id)
        if hit is None or now - hit[0] > self._THERMO_RESCAN_S:
            bound = {str(g.get("comfort_entity"))
                     for d, g in (getattr(self, "_device_goals", None) or {}).items()
                     if d != device_id and g.get("comfort_entity")}
            own = [getattr(live, a, None) for a in ("entity_id", "power_entity_id")]
            # (#1353 review) a sensor in the same ROOM is offered only to a
            # hot water tank; any other load takes one on its own device
            is_tank = getattr(type(live), "check_legionella_cycle", None) is not None
            # a payload must never break the sensor: no hass is no proposal
            found = find_heater_thermometer(getattr(self, "hass", None), own, bound,
                                            area_ok=is_tank)
            hit = (now, found[0] if found else None)
            cache[device_id] = hit
        best = hit[1]
        if not best or best["entity_id"] == goals.get("comfort_entity"):
            return {}
        return {"thermometer_proposal": {k: best[k] for k in ("entity_id", "name", "why")}}

    def _intent_payload(self, device_id: str) -> Dict[str, Any]:
        """(#1321) What the load engine decided for this load THIS cycle:
        ``{"intent": {"on", "source", "code"}}``. Absent until the first
        cycle. The card says it in words; nothing here is prose."""
        ask = getattr(self._surplus_controller, "load_intent", None)
        try:
            rec = ask(device_id) if callable(ask) else None
        except Exception:  # noqa: BLE001 — a payload must never break the sensor
            return {}
        if not (isinstance(rec, dict) and rec):
            return {}
        if not rec.get("code"):
            rec = {**rec, "code": self._unused_goals_code(
                self._surplus_controller.get_device(device_id))}
        return {"intent": rec}

    @staticmethod
    def _unused_goals_code(live: Any) -> str:
        """(#1536) The reason code when the user set goals this device's Mode
        does not use, else "". Display only: it is added to the payload after
        the decision, so no decider can read it."""
        from ..coordinator import reason_codes as RC
        from ..devices.base import DeviceControlMode
        codes: Dict[Any, str] = {
            DeviceControlMode.OFF: RC.LOAD_MODE_OFF_GOALS,
            DeviceControlMode.PEAK_ONLY: RC.LOAD_PEAK_ONLY_GOALS}
        code = codes.get(getattr(live, "stored_control_mode", None), "")
        if not code or getattr(live, "locked_by_operator", False) is True:
            return ""
        # a schedule that hands the device to SEM at its hours uses the goals
        if (getattr(live, "schedule_entity", "")
                and getattr(live, "schedule_mode", "") == DeviceControlMode.SURPLUS.value):
            return ""
        has_goals = (
            (getattr(live, "comfort_target", 0) and getattr(live, "comfort_limit", 0))
            or getattr(live, "step_down_action", "off") != "off"
            or getattr(live, "daily_min_runtime_sec", 0)
            or getattr(live, "daily_max_runtime_sec", 0)
            or (getattr(live, "stop_entity", "") and getattr(live, "stop_at", 0)))
        return code if has_goals else ""

    @staticmethod
    def _comfort_payload(live: Any) -> Dict[str, Any]:
        """(#705) The live band verdict, published beside the goals.

        The card must never re-derive the band from the goals — a frontend
        copy of the band logic is how the published state and the action
        drift apart. Only devices that HAVE a band (ClimateDevice today,
        switch loads in Phase 2) carry the block; ``disengaged`` is
        reported rather than omitted, so a climate device with goals set
        and a dead thermometer does not look identical to one that was
        never configured.
        """
        if live is None or not hasattr(live, "comfort_state"):
            return {}

        def _is_away(dev: ControllableDevice) -> bool:
            rule = getattr(dev, "away_pauses", None)
            return callable(rule) and rule() is True

        goal = UnifiedDeviceRegistry._tank_goal(live)
        try:
            out = {
                # (#1369) a tank's state is the goal's; its band_state is the
                # same reading and rules as ``comfort_state``
                "state": goal.band_state if goal else str(live.comfort_state),
                "reading_c": live._comfort_reading(),
                # so the chip says cooling vs heating without guessing —
                # from the band's own direction hook, not hvac_mode (a
                # switch heater has no hvac_mode).
                "hvac": live._comfort_direction(),
                # (#1344) the house is away and this heater is paused: the
                # state above reads disengaged then, so the card needs the
                # cause to say "away" and not "no band"
                "away": _is_away(live),
            }
        except Exception:  # noqa: BLE001 — a payload must never break the sensor
            return {}
        out.update(UnifiedDeviceRegistry._band_lines(live))
        # (#1081) Diagnose: the stored drift rows' summary (record only);
        # no rows, no key
        _ds = getattr(live, "drift_summary", None)
        _drift = _ds() if callable(_ds) else None
        if isinstance(_drift, dict) and _drift:
            out["drift"] = _drift
        return {"comfort": out} | UnifiedDeviceRegistry._goal_shadow(live)

    @staticmethod
    def _tank_goal(live: ControllableDevice) -> TankGoal | None:
        """(#1369, step 2) A hot water tank's goal object, or None for any
        other device (or a goal that cannot be built): the block then keeps
        its own derivation."""
        ask = getattr(live, "tank_goal", None)
        if not callable(ask):
            return None
        try:
            goal = ask()
        except Exception:  # noqa: BLE001 — a payload must never break the sensor
            return None
        from ..devices.tank_goal import TankGoal
        return goal if isinstance(goal, TankGoal) else None

    @staticmethod
    def _goal_shadow(live: ControllableDevice) -> Dict[str, Any]:
        """(#1369, step 1) Where a tank's goal object differed from today's
        decision — diagnostics only, and absent while there is nothing to say."""
        diffs = getattr(live, "tank_goal_diffs", None)
        errors = getattr(live, "tank_goal_errors", 0)
        if not isinstance(diffs, dict) or not isinstance(errors, int):
            return {}
        if not (diffs or errors):
            return {}
        return {"goal_shadow": {"diffs": dict(diffs), "errors": errors}}

    @staticmethod
    def _band_lines(live: Any) -> Dict[str, Any]:
        """(#1321) The band's lines in °C, as the engine holds them: Keep at,
        the line a planned run starts under, how far the sun may go and the
        too-cold limit. From the device, never re-derived by the card. Empty
        for a band that is not set."""
        if not (getattr(live, "comfort_target", None)
                and getattr(live, "comfort_limit", None)):
            return {}
        try:
            keep, extra, limit = (float(v) for v in live._comfort_thresholds_c())
            gap_fn = getattr(live, "comfort_goal_start_gap_c", None)
            gap = float(gap_fn()) if callable(gap_fn) else 0.0
            cooling = live._comfort_direction() == "cool"
        except Exception:  # noqa: BLE001 — an unreadable band publishes no lines
            return {}
        sign = 1.0 if cooling else -1.0
        top = keep - sign * extra
        # (#1369) a tank's lines come from its goal: Keep at, the limit and
        # the band's top (Keep at + Extra, at most the Legionella target and
        # the user's stop). Without a usable top the typed one stands.
        goal, goal_top = UnifiedDeviceRegistry._tank_goal(live), False
        if goal is not None and not cooling:
            keep = goal.keep_at if goal.keep_at is not None else keep
            limit = goal.too_cold_below if goal.too_cold_below is not None else limit
            if goal.band_top is not None:
                top, goal_top = goal.band_top, True
        # (#1369) the engine's own top: Keep at + Extra, capped at the
        # Legionella target on a hot water tank
        _top_fn = getattr(live, "_band_fields_top_c", None)
        if callable(_top_fn) and not cooling and not goal_top:
            try:
                _t = _top_fn()
                if _t is not None:
                    top = float(_t)
            except Exception:  # noqa: BLE001 — the typed top stands
                pass
        # (#1369) the user's own stop on the tank's temperature ends a run
        # first when it is lower: the card names the real top
        _stop_fn = getattr(live, "user_stop_c", None)
        _stop = None
        if callable(_stop_fn) and not cooling:
            try:
                _stop = _stop_fn()
            except Exception:  # noqa: BLE001
                _stop = None
            if _stop is not None:
                top = min(top, float(_stop))
        return {
            "keep_c": round(keep, 2),
            "start_c": round(keep + sign * gap, 2),
            "max_c": round(top, 2),
            # (#1369) a stop below the Legionella target: no disinfection
            # only while a run is due within a day: the rest of the time the
            # card says what the tank does next, not this
            "legionella_blocked": (getattr(live, "legionella_blocked_by_stop", False) is True
                                   and getattr(live, "legionella_due_within_a_day", False) is True),
            "stop_c": (round(float(_stop), 1) if _stop is not None else None),
            "legionella_c": (round(float(live.legionella_target_temp), 1)
                             if getattr(live, "legionella_target_temp", None) else None),
            "limit_c": round(limit, 2),
            # (#1102) the device's own run — the tank heats past Keep at
            "own_run": getattr(live, "runs_without_surplus", False) is True,
            # (#1369) that run started early, in a sunny hour
            "own_run_early": (getattr(live, "runs_without_surplus", False) is True
                              and getattr(live, "_legionella_early", False) is True
                              and getattr(live, "legionella_overdue", False) is not True),
            # (#1369) the minimum pause holds the next start: until when
            "pause_until": UnifiedDeviceRegistry._pause_until(live),
            # (#1369) a Legionella run is due within a day: it may start in
            # the next sunny hour
            "own_run_soon": getattr(live, "legionella_early_window", False) is True,
            # (#1369) the tank drew power for two hours and did not warm
            "heating_fault": getattr(live, "heating_fault", False) is True,
            # (#1369) the boiler's own thermostat cut it off at this reading
            "own_thermostat_c": (float(live.own_thermostat_c)
                                 if isinstance(getattr(live, "own_thermostat_c", None), (int, float))
                                 else None),
            # (#1102) may a planned hour be BOUGHT to reach Keep at? The
            # device's own rule; without it only the sun keeps the tank.
            "may_buy": UnifiedDeviceRegistry._may_buy(live),
            # (#1349) may it reach Keep at at night from the house battery?
            "may_use_battery": UnifiedDeviceRegistry._may_use_battery(live),
            # (#705/#1349) the band rides the unit's own live setpoint: Keep
            # at IS that setpoint, the typed limit only gives its distance.
            # The card shows these lines, not the typed numbers.
            "anchored": UnifiedDeviceRegistry._anchored(live),
            # (#1081) the pre-heat tick: what is stored (only when true) and
            # whether this load can do it (only when it can). An absent key
            # reads as off / not offered, so every other load publishes what
            # it always did.
            **({"preheat": True} if getattr(live, "preheat", False) is True else {}),
            **({"preheat_ok": True} if UnifiedDeviceRegistry._preheat_ok(live) else {}),
        }

    @staticmethod
    def _pause_until(live: ControllableDevice) -> str | None:
        """(#1369) "HH:MM" the minimum pause ends, or None when no pause
        holds the next start."""
        try:
            from datetime import datetime, timedelta
            from homeassistant.util import dt as dt_util
            off = getattr(live, "_last_deactivated", None)
            secs = float(getattr(live, "min_off_seconds", 0) or 0)
            if not isinstance(off, datetime) or secs <= 0 or getattr(live, "is_active", False):
                return None
            end = off + timedelta(seconds=secs)
            now = datetime.now(end.tzinfo) if end.tzinfo else datetime.now()
            if end <= now:
                return None
            # the min-run clock is the process's local time: shown in HA's zone
            aware = end if end.tzinfo else end.astimezone()
            return dt_util.as_local(aware).strftime("%H:%M")
        except Exception:  # noqa: BLE001
            return None

    @staticmethod
    def _may_buy(live: ControllableDevice) -> bool:
        ask = getattr(live, "comfort_goal_may_buy", None)
        try:
            return ask() is True if callable(ask) else False
        except Exception:  # noqa: BLE001 — an unreadable rule buys nothing
            return False

    @staticmethod
    def _preheat_ok(live: ControllableDevice) -> bool:
        ask = getattr(live, "comfort_preheat_supported", None)
        try:
            return ask() is True if callable(ask) else False
        except Exception:  # noqa: BLE001 — an unreadable rule offers nothing
            return False

    @staticmethod
    def _anchored(live: ControllableDevice) -> bool:
        ask = getattr(live, "_comfort_anchor_c", None)
        try:
            return callable(ask) and ask() is not None
        except Exception:  # noqa: BLE001 — a broken anchor is no anchor
            return False

    @staticmethod
    def _may_use_battery(live: ControllableDevice) -> bool:
        ask = getattr(live, "comfort_goal_may_use_battery", None)
        try:
            return ask() is True if callable(ask) else False
        except Exception:  # noqa: BLE001 — an unreadable rule takes nothing
            return False

    async def async_set_manual_mapping(
        self,
        energy_sensor: str,
        control_entity: str,
        control_type: str = "switch",
        *,
        service: Optional[str] = None,
        param: Optional[str] = None,
        shed_value: Optional[float] = None,
        restore_value: Optional[float] = None,
    ) -> None:
        """User maps a control for a device. Persists and re-syncs.

        Entity-based types (``switch``/``current``/``input_boolean``) store the
        chosen ``entity``. ``service`` stores the call definition
        (``service``/``param``/``shed_value``/``restore_value``) that
        ``load_management`` invokes to shed/restore — it has no entity (#219).
        """
        if control_type == "service":
            control: Dict[str, Any] = {
                "type": "service",
                "service": service,
                "param": param or "current",
                "shed_value": shed_value if shed_value is not None else 0,
                "restore_value": restore_value if restore_value is not None else 16,
                "discovered_via": "manual_mapping",
            }
            detail = service
        else:
            control = {
                "type": control_type,
                "entity": control_entity,
                "discovered_via": "manual_mapping",
            }
            detail = control_entity

        self._manual_mappings[energy_sensor] = control
        await self._save_storage()
        await self.async_refresh_devices()

        _LOGGER.info(
            "Manual mapping set: %s → %s (%s)", energy_sensor, detail, control_type
        )

    async def _adopt_legacy_device_flags(self) -> None:
        """Seed the #650 override stores from LoadManagement — ONCE per session.

        Only non-default values are adopted (critical=True, hands-off=True):
        those are the ones a user had to click for, and only the OLD code path
        could have put them in the LM dict without a matching override.

        (#888) "A user had to click for it" is the whole justification, so it
        has to be TRUE of every key read here. It was not: the permission half
        used to accept the DERIVED ``is_controllable`` flag, which SEM writes
        itself for every row. ``is_critical`` is derived too (it mirrors the
        override), but a derived True can only come FROM an override that
        already exists, so re-adopting it is a no-op rather than a fabrication.

        One-shot by design. After the first sync the LM dict holds the
        REGISTRY's values, so a second pass would read our own output back — and
        would re-apply an opt-out the user had just cleared (re-enabling
        "controllable" removes the key, which this would helpfully restore).
        Deferred, not skipped, while the load manager is still empty.
        """
        if self._legacy_flags_adopted:
            return
        lm = self._load_manager
        if not lm or not getattr(lm, "_devices", None):
            return  # LM not up yet — try again on the next refresh
        self._legacy_flags_adopted = True
        crit = ctrl = 0
        _crit_ids: list[Any] = []
        _ctrl_ids: list[Any] = []
        for did, info in lm._devices.items():
            if not did.startswith("energy_dashboard_") or not isinstance(info, dict):
                continue
            if info.get("is_critical") is True and did not in self._critical_overrides:
                self._critical_overrides[did] = True
                _crit_ids.append(did)
                crit += 1
            # (#888) THE PERMISSION AXIS, asked of the module that owns it.
            #
            # This used to ALSO accept ``is_controllable is False`` as the
            # user's opt-out, on the stated premise that "the registry always
            # derives those rows WITH a handle". That premise is false:
            # ``_sync_to_load_manager`` writes ``is_controllable`` for EVERY
            # Energy-Dashboard device (see the derived write above), and
            # ``UnifiedDevice.is_controllable`` is ``has_control_handle and
            # not user_hands_off`` — so a device whose switch simply had not
            # been discovered yet wrote False as ARITHMETIC, and this read it
            # back as a PREFERENCE. SEM told itself to keep its hands off a
            # load nobody had opted out of, permanently, with no way to undo
            # it from any surface.
            #
            # ``device_axes.user_hands_off`` refuses that legacy fallback on
            # purpose, in its own words: "reading it here too would count the
            # same bit twice and, worse, would re-mix the axes this module
            # exists to separate." #780 migrated every consumer except this
            # one.
            if user_hands_off(info) and did not in self._controllable_overrides:
                self._controllable_overrides[did] = False
                _ctrl_ids.append(did)
                ctrl += 1
        if crit or ctrl:
            await self._save_storage()
            _LOGGER.info(
                "Adopted %d critical / %d hands-off flag(s) from LoadManagement "
                "(#650): critical=%s hands_off=%s",
                crit, ctrl, _crit_ids[:6], _ctrl_ids[:6],
            )

    async def async_set_device_flag(
        self, device_id: str, flag: str, value: bool
    ) -> None:
        """Persist a "critical" / "controllable" toggle from the priority card (#650).

        Pre-fix these two went straight into ``LoadManagement._devices`` and
        nowhere else, so ``_sync_to_load_manager`` — which REPLACES that entry
        wholesale — dropped them on the next rebuild (drag, the 35 s
        re-discovery, a config change, restart). Stored here alongside the
        priority / control-mode / dependency overrides so the rebuild re-applies
        them instead of wiping them.

        Args:
            device_id: e.g. ``energy_dashboard_pond_pump``
            flag: ``"critical"``, or the hands-off toggle under either name —
                ``"hands_off"`` (#780, where ``value`` is "SEM may touch it",
                same polarity as the card has always sent) or the legacy
                ``"controllable"``.
            value: the toggle's new state.
        """
        if flag == "critical":
            self._critical_overrides[device_id] = bool(value)
        elif flag in ("hands_off", "controllable"):
            if value:
                # Re-enabling means "go back to what the control config says" —
                # an override of True can't create controllability that isn't
                # there (see UnifiedDevice.controllable_override).
                self._controllable_overrides.pop(device_id, None)
            else:
                self._controllable_overrides[device_id] = False
        else:
            _LOGGER.warning("Unknown device flag %r for %s (#650)", flag, device_id)
            return

        await self._save_storage()
        await self.async_refresh_devices()
        _LOGGER.info("Updated %s %s = %s (persisted)", device_id, flag, bool(value))

    async def async_remove_manual_mapping(self, energy_sensor: str) -> bool:
        """Remove a manual mapping so the device reverts to auto-discovery (#219).

        Returns True if a mapping was removed. After removal, a re-sync re-runs
        discovery — the device gets its auto-detected control again, or none
        (e.g. a meter-only device), which is the "clear it and leave it" intent.
        """
        if energy_sensor not in self._manual_mappings:
            return False
        del self._manual_mappings[energy_sensor]
        await self._save_storage()
        await self.async_refresh_devices()
        _LOGGER.info("Manual mapping removed: %s", energy_sensor)
        return True

    async def async_update_priority_overrides(
        self, priorities: List[Dict[str, Any]]
    ) -> None:
        """Update priority overrides from drag-and-drop. Re-syncs."""
        for item in priorities:
            device_id = item.get("device_id")
            priority = item.get("priority")
            if device_id and priority is not None:
                self._priority_overrides[device_id] = int(priority)

        await self._save_storage()
        # (#890) Apply to the live objects the ED rebuild below does not
        # re-create (direct + service-registered devices) — and apply NOW,
        # not on the next cycle: the rebuild returns early on an install
        # without an Energy Dashboard, and the service response is read as
        # "it took".
        self.refresh_direct_device_overrides()
        await self.async_refresh_devices()

    async def update_device_control_mode(self, device_id: str, mode: str) -> None:
        """Update a device's control mode and persist (#49).

        Args:
            device_id: Device identifier (e.g., "energy_dashboard_heizband")
            mode: "off", "peak_only", or "surplus"
        """
        from ..devices.base import DeviceControlMode
        try:
            control_mode = DeviceControlMode(mode)
        except ValueError:
            _LOGGER.warning("Invalid control mode '%s' for %s", mode, device_id)
            return

        self._control_mode_overrides[device_id] = mode
        self._user_control_modes.add(device_id)   # (#1119)
        # (#559 Phase 0) mode changes on service-registered devices persist
        # in their registration spec so the re-register at boot applies them.
        if device_id in self._service_registrations:
            self._service_registrations[device_id]["control_mode"] = mode

        # Apply to running surplus device if registered
        # (#896) the effective mode: the host guard may hold "surplus" back
        control_mode = DeviceControlMode(self.control_mode_for(device_id))
        mode = control_mode.value
        surplus_device = self._surplus_controller.get_device(device_id)
        if surplus_device:
            surplus_device.control_mode = control_mode
            _LOGGER.info(
                "Updated %s control mode to %s", device_id, mode,
            )
            # (#1335) That is all this handler does. Whether SEM lets go of
            # the load is layer 1's Off branch (a load SEM started is stopped
            # once, an adopted one released with no write, the user's own
            # left alone — #847), and the stop goes through
            # ``reconcile_load``, where the user's Off beats the minimum run
            # and observer mode withholds it. The service caller asks for a
            # refresh, so the stop lands at once.

        # (#649) Keep the load manager's copy in step NOW. It is only rebuilt by
        # the 35 s rediscovery, so until then a device the user has just handed
        # to the surplus controller would still be a peak-shed candidate there —
        # two writers on the same switch, which is the bug this flag exists for.
        lm_info = (
            self._load_manager._devices.get(device_id)
            if self._load_manager is not None else None
        )
        if lm_info is not None:
            lm_info["control_mode"] = mode
            lm_info["surplus_managed"] = surplus_device is not None

        await self._save_storage()

    def sync_cycle_priorities(self, has_battery_reading: Any, charger_rows: Any) -> int | None:
        """(#625, extracted from the coordinator cycle) Per-cycle priority-list
        upkeep: latch the battery row once a real reading was seen (#576 — a
        transient SOC dropout must not flicker the row out), hand the
        configured chargers to the registry as first-class rows (#576 P2.1),
        and make the drag store authoritative for directly-registered devices
        (#602/#576). Returns the battery's list priority (or None).
        Never raises — a registry hiccup must not break the cycle."""
        try:
            if has_battery_reading:
                self._has_battery = True
            battery_priority = self.battery_surplus_priority()
            self.set_ev_chargers(charger_rows)
            self.refresh_direct_device_overrides()
            return battery_priority
        except Exception:  # pragma: no cover - never break the cycle
            return None

    async def async_set_dependency(self, device_id: str, depends_on: Any) -> None:
        """Set (or clear) a device's "Requires" link and persist it (#122/#576).

        Stored in the registry (``_dependency_overrides``) so it survives every
        device rebuild — a drag, the 35s re-discovery, a config change, or a
        restart — instead of only living on the transient live device (which
        got wiped on each re-sync). Applied live immediately too.
        """
        # Guard against self-dependency (device requires itself) — it would
        # deadlock activation forever and persist across restarts (ruflo HIGH).
        deps = [str(d) for d in (
            depends_on if isinstance(depends_on, (list, tuple)) else [depends_on]
        ) if d and str(d) != device_id]
        # Guard against a TRANSITIVE cycle (A requires B, B requires A) — a
        # multi-hop self-dependency that the single-hop guard above misses. It
        # would deadlock BOTH devices (each waits on the other) and persist
        # across restarts (ruflo MEDIUM). Reject the write, keep the old link.
        cyclic = [d for d in deps
                  if self._dependency_would_cycle(device_id, d)]
        if cyclic:
            _LOGGER.warning(
                "Rejected circular dependency: %s requires %s (would form a "
                "cycle); keeping the existing link", device_id, cyclic,
            )
            deps = [d for d in deps if d not in cyclic]
        if deps:
            self._dependency_overrides[device_id] = deps
        else:
            self._dependency_overrides.pop(device_id, None)
        # Service-registered devices carry depends_on in their spec too.
        if device_id in self._service_registrations:
            self._service_registrations[device_id]["depends_on"] = deps
        live = self._surplus_controller.get_device(device_id)
        if live is not None:
            live.depends_on = list(deps)
        await self._save_storage()
        _LOGGER.info("Device dependency set: %s requires %s", device_id, deps or "nothing")

    def _effective_parents(self, node: str) -> list[Any]:
        """Every device ``node`` currently requires, across BOTH stores (#662).

        A "requires" edge can be written from two places that persist
        separately: the UI / ``set_device_property`` path lands in
        ``_dependency_overrides``, the ``register_surplus_device`` service
        lands in ``_service_registrations[id]["depends_on"]``. Walking only
        the first made the cycle guard blind to any loop whose other half
        came from a service registration — service sets a→b, UI sets b→a,
        the walk from ``a`` found no parents and the cycle was created.

        Both branches gate on ``isinstance`` before iterating: a hand-edited
        store can hold a bare string, and ``list("pump")`` would push the
        characters ``p, u, m, p`` onto the walk as if they were device ids.
        The result is de-duplicated — ``async_set_dependency`` deliberately
        mirrors an edge into both stores for service-registered devices, so
        the same parent legitimately appears twice.
        """
        parents: list[Any] = []
        for store in (
            self._dependency_overrides.get(node),
            (self._service_registrations.get(node) or {}).get("depends_on"),
        ):
            if isinstance(store, (list, tuple)):
                parents.extend(str(d) for d in store)
        seen: set[str] = set()
        return [p for p in parents if not (p in seen or seen.add(p))]  # type: ignore[func-returns-value]  # add answers None, so a new parent stays

    def _dependency_would_cycle(self, device_id: str, new_parent: str) -> bool:
        """Would making ``device_id`` require ``new_parent`` close a cycle?

        True iff ``device_id`` is already reachable UP the existing "requires"
        graph from ``new_parent`` (so the new edge would loop back). Walks ALL
        parents (a device can require several — the ``[0]``-only walk of the
        retired ``validate_dependencies`` missed every cycle that ran through
        a second dependency, #662) with a visited-set, so it's bounded even if
        the stored graph already contains a stray cycle."""
        if device_id == new_parent:
            return True
        stack = [new_parent]
        seen = set()
        while stack:
            node = stack.pop()
            if node == device_id:
                return True
            if node in seen:
                continue
            seen.add(node)
            stack.extend(self._effective_parents(node))
        return False

    def _sanitize_dependency_cycles(self) -> bool:
        """Break any cycle already present in restored storage (#662).

        The write-path guard rejects new cyclic edges, but it can only
        protect writes it sees: a store written before the guard existed
        (≤ v1.7.5-beta.2), or hand-edited, can hold a loop. Both devices in
        a cycle then wait on each other forever under the default
        ``dependency_mode='must_active'`` and never start.

        Cleans **both** stores in one pass. Doing only
        ``_dependency_overrides`` would leave two failure modes (ruflo
        review): a cycle written entirely through ``register_surplus_device``
        survives untouched and still deadlocks, and — worse — it then
        poisons the guard, because re-registering the *innocent* direction
        of that stale pair walks up through the surviving reverse edge and
        gets falsely rejected.

        Rebuilds edge by edge in deterministic order against a graph that
        starts empty, keeping only edges that don't close a loop, so an
        already-cyclic store can't make the walk itself wrong. Returns True
        if anything was dropped, so the caller can persist the repair —
        otherwise the warning would fire on every restart forever.

        **Tiebreak, when a cycle spans the two stores:** every edge is a
        candidate for dropping, and which one survives is decided purely by
        replay order — ``_dependency_overrides`` edges are replayed first, so
        the UI-set link wins and the service-registered one is dropped. That
        is the deliberate choice: the override store is what the user set by
        hand in the config card, while ``depends_on`` comes from an
        integration's ``register_surplus_device`` call, which will be replayed
        (and re-validated by the write-path guard) on its next registration.
        Within a single store the tiebreak is ``sorted()`` by device id.
        """
        orig_ovr = self._dependency_overrides
        orig_svc_deps = {
            did: reg.get("depends_on")
            for did, reg in (self._service_registrations or {}).items()
            if isinstance(reg, dict) and reg.get("depends_on")
        }
        cleaned_ovr: Dict[str, list[Any]] = {}
        cleaned_svc: Dict[str, list[Any]] = {}
        dropped: list[Any] = []

        def _edges(store: dict[str, Any], tag: str) -> Any:
            for node in sorted(store):
                raw = store.get(node)
                if not isinstance(raw, (list, tuple)):
                    continue
                for parent in raw:
                    yield node, str(parent), tag

        try:
            # Swap in the empty graph so each candidate edge is validated
            # against only the edges already admitted. Safe without a lock:
            # this is sync, on HA's single-threaded event loop, with no
            # await between the swap and the restore below.
            self._dependency_overrides = cleaned_ovr
            for did in orig_svc_deps:
                self._service_registrations[did]["depends_on"] = []
            for node, parent, tag in [
                *_edges(orig_ovr, "ovr"),
                *_edges(orig_svc_deps, "svc"),
            ]:
                if self._dependency_would_cycle(node, parent):
                    dropped.append(f"{node}→{parent}")
                    continue
                target = cleaned_ovr if tag == "ovr" else cleaned_svc
                target.setdefault(node, []).append(parent)
                if tag == "svc":
                    self._service_registrations[node]["depends_on"] = list(
                        target[node]
                    )
        except Exception:  # pragma: no cover — never block startup
            self._dependency_overrides = orig_ovr
            for did, deps in orig_svc_deps.items():
                self._service_registrations[did]["depends_on"] = deps
            return False
        if dropped:
            _LOGGER.warning(
                "Dropped %d circular dependency link(s) found in stored "
                "device config: %s. Those devices would each have waited on "
                "the other and never started; re-add the link in the "
                "direction you meant.",
                len(dropped), ", ".join(dropped),
            )
        return bool(dropped)

    async def _save_storage(self) -> None:
        """Persist manual mappings, priority overrides, and control modes."""
        data = {
            "mappings": self._manual_mappings,
            "priority_overrides": self._priority_overrides,
            "control_modes": self._control_mode_overrides,
            "dependencies": self._dependency_overrides,
            "critical_overrides": self._critical_overrides,          # (#650)
            "controllable_overrides": self._controllable_overrides,  # (#650)
            # (#888) the persisted adoption latch. Once True, adoption never
            # runs again on this install — so SEM's own echo in the
            # LoadManagement store can never be re-read as the user's word,
            # and a genuine opt-out set afterwards survives every upgrade.
            "legacy_flags_adopted": bool(self._legacy_flags_adopted),
            "rated_power_overrides": self._rated_power_overrides,
            "rated_power_rule": RATED_POWER_RULE,                 # (#1067)
            "rated_power_recheck": sorted(self._ratings_to_recheck),
            "service_registrations": self._service_registrations,
            "device_goals": self._device_goals,
            "control_modes_user": sorted(self._user_control_modes),   # (#1119)
        }
        await self._store.async_save(data)
        copy_store = getattr(self, "_copy_store", None)
        if copy_store is not None:
            # (#1253) the copy is a safety net; it must never fail the real save
            try:
                await copy_store.async_save({
                    "legacy_flags_adopted": data["legacy_flags_adopted"],
                    "control_modes_user": data["control_modes_user"],
                })
            except Exception as err:  # noqa: BLE001
                _LOGGER.warning("(#1253) could not save the marks copy: %s", err)
        _LOGGER.debug("Saved device mappings to storage")

    def discover_ev_charger(self) -> Dict[str, Any]:
        """Auto-discover EV charger config from known integrations.

        Delegates to hardware_detection.discover_ev_charger_from_registry()
        which queries the entity registry for supported EV charger integrations.

        Returns:
            Dict with config keys (ev_connected_sensor, ev_charging_sensor, etc.)
            Only includes keys where entities were found.
        """
        return discover_ev_charger_from_registry(self.hass)

    def _get_power_rating(self, power_sensor: Optional[str]) -> float:
        """Get current power reading from sensor."""
        if not power_sensor:
            return 0.0
        state = self.hass.states.get(power_sensor)
        if state and state.state not in ("unknown", "unavailable"):
            try:
                # (#829) a rating is a characterization, not a live reading —
                # unrounded this mirrored the sensor tick for tick. 10 W
                # steps: a 37.5->40.1 W jitter stays 40, and a 42 W load
                # still gets a rating instead of the 0 that 100 W gave it.
                return float(round(finite_float(state.state) / 10.0) * 10)
            except (ValueError, TypeError):
                pass
        return 0.0

    @staticmethod
    def _coarse_w(value: float) -> int:
        """(#829) A live power for the device map, in 100 W steps.

        The map rides the attributes of ``sensor.sem_controllable_devices_count``
        — a count, state "1" all day — and raw watts in it made that sensor
        write a row EVERY cycle (8,099/day on PROD). Cards read live power from
        each row's ``power_entity`` (system-diagram precedent); this value is
        the fallback for rows without one, and 100 W steps change only when
        the load actually changes.
        """
        try:
            return int(round(float(value or 0.0) / 100.0) * 100)
        except (TypeError, ValueError):
            return 0

    def _rated_power_for(self, device_id: str, power_sensor: Optional[str]) -> float:
        """(#559) The device's rated power for the Control card.

        Prefers the live ControllableDevice's ``rated_power`` — a stable value
        that self-calibrates to the real draw when the load runs — over the raw
        power sensor, which reads 0 W whenever the load is off. Falls back to the
        live sensor reading when no device is registered (or its rating is 0).
        """
        # (#896) the LM sync reads this too, and it already tolerates a
        # registry with no surplus controller — so must the accessor.
        sc = self._surplus_controller
        live = sc.get_device(device_id) if sc is not None else None
        rated = float(getattr(live, "rated_power", 0) or 0) if live else 0.0
        if rated > 0:
            return rated
        return self._get_power_rating(power_sensor)

    def _rating_measured_for(self, device_id: str) -> Optional[bool]:
        """(#1326) Whether ``power_rating`` is a measurement or the 1 kW
        placeholder an unmeasured switch load starts with. None when no live
        device exists yet: the row then shows the sensor's own reading."""
        sc = self._surplus_controller
        live = sc.get_device(device_id) if sc is not None else None
        if live is None:
            return None
        if float(getattr(live, "rated_power", 0) or 0) <= 0:
            return None
        return bool(getattr(live, "rated_power_measured", True))

    def _initial_rated_power(self, device_id: str, power_sensor: Optional[str]) -> float:
        """(#576) The rated power to hand a freshly-built device.

        A persisted, self-calibrated value wins — so a sensor-equipped load
        keeps its learned rating across a restart / rebuild instead of dropping
        back to the 1 kW floor. Else 0, which ``SwitchDevice.__init__`` turns
        into the 1 kW default, labelled unmeasured.

        (#1067) Not the live sensor reading: one reading is not a rating. A
        load that happened to be starting when the device was built handed
        its start peak in as a measured rating, the up-only paths kept it, and
        the store made it permanent. The history seed and the live hold
        (``calibrate_rated_power``) learn the level it holds instead.
        ``power_sensor`` stays for the callers' signature."""
        override = float(self._rated_power_overrides.get(device_id, 0) or 0)
        if override > 0:
            self._built_from_store[device_id] = override
            return override
        self._built_from_store.pop(device_id, None)
        return 0.0

    def _capture_calibrated_ratings(self) -> bool:
        """(#576) Snapshot any rating a live device self-calibrated UP to, into
        the persistent overrides — BEFORE ``_sync_to_surplus_controller`` rebuilds
        the devices and resets ``rated_power`` to the default. Returns True if
        anything changed.

        (#744) What earns a place in the store is a MEASUREMENT, not a number
        above 1 kW. The old ``rated > _DEFAULT_RATED_POWER`` test conflated the
        two: it kept the placeholder out (right) by throwing away every load
        smaller than the placeholder (wrong), so an 8 W light could never carry
        its real draw across a rebuild. ``rated_power_measured`` separates them.
        """
        dirty = False
        for did, dev in getattr(self._surplus_controller, "_devices", {}).items():
            if getattr(dev, "is_ev", False) or not getattr(dev, "power_entity_id", None):
                continue
            rated = getattr(dev, "rated_power", None)
            if rated is None:
                continue
            if not getattr(dev, "rated_power_measured", True):
                continue          # still the invented placeholder — not ours to keep
            if getattr(dev, "rated_power_given", False) is True:
                continue          # (#1409) the user's number: a setting, not a measurement
            rated = float(rated)
            prev = float(self._rated_power_overrides.get(did, 0) or 0)
            if rated > prev:
                self._rated_power_overrides[did] = rated
                # (#1067) the load held more than the saved number: that
                # settles its re-check — it was not a start peak above it.
                self._ratings_to_recheck.discard(did)
                dirty = True
        return dirty

    def _capture_accrued_runtimes(self) -> 'Dict[str, tuple[Any, ...]]':
        """(#586) Snapshot each live device's accrued daily runtime + meter day
        BEFORE ``_sync_to_surplus_controller`` rebuilds the auto-discovered
        devices (which resets ``_daily_runtime_accumulated_sec`` to 0.0).

        Only records devices that have actually accrued something for a known
        meter day — a fresh device (0.0) has nothing worth preserving. Paired
        with :meth:`_restore_accrued_runtimes`."""
        snapshot: Dict[str, tuple[Any, ...]] = {}
        for did, dev in getattr(self._surplus_controller, "_devices", {}).items():
            meter_day = getattr(dev, "_daily_runtime_meter_day", None)
            accrued = float(getattr(dev, "_daily_runtime_accumulated_sec", 0.0) or 0.0)
            if meter_day is not None and accrued > 0.0:
                snapshot[did] = (accrued, meter_day)
        return snapshot

    def _restore_accrued_runtimes(self, snapshot: 'Dict[str, tuple[Any, ...]]') -> None:
        """(#586) Re-apply a pre-rebuild runtime snapshot onto the rebuilt
        devices. A freshly rebuilt auto-discovered device starts at 0.0; this
        refills it so its DAGDOEL progress survives the rebuild.

        Only fills a device that came back EMPTY — never clobbers runtime that
        already accrued (a service-registered device keeps its live object
        across the sync, so its value is intact and must be left alone)."""
        for did, (accrued, meter_day) in snapshot.items():
            dev = self._surplus_controller.get_device(did)
            if dev is None:
                continue
            if float(getattr(dev, "_daily_runtime_accumulated_sec", 0.0) or 0.0) <= 0.0:
                dev._daily_runtime_accumulated_sec = accrued
                dev._daily_runtime_meter_day = meter_day

    def _rated_devices(self) -> Any:
        """(#576) The live devices whose rating is learned from a power
        sensor: not a charger, with a sensor and a ``rated_power``."""
        for did, dev in list(getattr(self._surplus_controller, "_devices", {}).items()):
            if getattr(dev, "is_ev", False) or not getattr(dev, "power_entity_id", None):
                continue
            if getattr(dev, "rated_power", None) is None:
                continue
            if getattr(dev, "rated_power_given", False) is True:
                continue          # (#1409) the user's number stands
            yield did, dev

    def _drop_ratings_of_given_devices(self) -> bool:
        """(#1409) Forget the saved rating of a device whose rating is the
        user's own number. Before, a setting was saved as if it had been
        measured, and the save only ever went up — so lowering the setting
        changed nothing. Returns True if anything was dropped."""
        dirty = False
        for did, dev in list(getattr(self._surplus_controller, "_devices", {}).items()):
            if getattr(dev, "rated_power_given", False) is not True:
                continue
            if self._rated_power_overrides.pop(did, None) is not None:
                dirty = True
            self._ratings_to_recheck.discard(did)
            self._built_from_store.pop(did, None)
        return dirty

    async def _seed_and_apply_ratings(self) -> bool:
        """(#576) After the rebuild: (a) apply a persisted override to any live
        device that came back at a lower rating, and (b) for a sensor-equipped
        device we haven't learned yet, seed its rating from the level the power
        sensor held in its recorder history (#1067: held, not the highest
        reading). (#1067) A rating saved under the old rule is checked against
        that history too. Returns True if anything changed."""
        # (#1067) Read the recorder first, then decide in one pass with no
        # await in it: a rebuild can replace the device objects while a read
        # waits, and a decision taken on the old object would be lost.
        # (#967) ``_history_seeds_enabled`` is False until Home Assistant
        # has started. The device is NOT marked as attempted while it is
        # off, so the seed still happens — one pass later, off the setup
        # path.
        held_by_did: Dict[str, float] = {}
        dropped = self._drop_ratings_of_given_devices()
        if self._history_seeds_enabled:
            for did, dev in self._rated_devices():
                override = float(self._rated_power_overrides.get(did, 0) or 0)
                if (
                    (override <= 0 or did in self._ratings_to_recheck)
                    and did not in self._rating_seed_attempted
                ):
                    self._rating_seed_attempted.add(did)
                    held_by_did[did] = await self._history_held_power(
                        dev.power_entity_id)
        dirty = dropped
        for did, dev in self._rated_devices():
            override = float(self._rated_power_overrides.get(did, 0) or 0)
            # (#744) Does the rebuilt device hold a real number or the 1 kW
            # placeholder? Everything below turns on that, not on 1000.
            measured = bool(getattr(dev, "rated_power_measured", True))
            rated_now = float(getattr(dev, "rated_power", 0) or 0)
            held = float(held_by_did.get(did, 0.0) or 0.0)
            if did in self._ratings_to_recheck:
                # (#1067) Saved under the old rule: it may be a start peak.
                # Until the history answers, it is applied only over the 1 kW
                # placeholder (#744: any measurement beats an invention) — a
                # device built from it already has it, and a device given its
                # own rating must not be raised to a peak.
                if held <= 0 or held * RATED_POWER_START_PEAK_RATIO < override:
                    if not measured and override > 0:
                        dev.rated_power = override
                        dev.rated_power_measured = True
                        if hasattr(dev, "min_power_threshold"):
                            dev.min_power_threshold = override
                    continue   # no run in the history, or only idle: ask again
                self._rated_power_overrides[did] = held
                self._ratings_to_recheck.discard(did)
                dirty = True
                if self._built_from_store.get(did) == rated_now:
                    # the device carries the old number: it moves either way
                    dev.rated_power = held
                    dev.rated_power_measured = True
                    if hasattr(dev, "min_power_threshold"):
                        dev.min_power_threshold = held
                    continue
                override = held
            # (b) one-shot history seed for a device we've never learned. ANY
            # real history is a measurement — including 8 W. The old
            # ``> _DEFAULT_RATED_POWER`` gate discarded exactly the small loads
            # that needed the correction most (#744).
            elif override <= 0 and held > 0 and (not measured or held > rated_now):
                override = held
                self._rated_power_overrides[did] = held
                dirty = True
            # (a) apply the learned rating if the rebuilt device is below it —
            # or, while it still holds only the placeholder, in EITHER
            # direction: a measured 8 W beats an invented 1 kW (#744).
            if override > 0 and (not measured or override > rated_now):
                dev.rated_power = override
                dev.rated_power_measured = True
                if hasattr(dev, "min_power_threshold"):
                    dev.min_power_threshold = override
        return dirty

    async def _history_held_power(self, power_sensor: str, days: int = 7) -> float:
        """(#576) The load's real running draw from the power sensor's last
        ``days`` of history. 0.0 if the recorder is unavailable or has no
        usable history.

        (#1067) The highest level the sensor HELD for ``RATED_POWER_HOLD_S``,
        not the highest reading: one compressor start in seven days used to
        be the rating. (#641) In watts — the history rows carry no unit, so
        the sensor's unit now scales them (a kW sensor seeded 2 kW as 2 W)."""
        from homeassistant.util import dt as dt_util

        from ..coordinator.recorder_history import read_states
        from ..coordinator.units import power_unit_scale

        live = self.hass.states.get(power_sensor)
        if live is None:
            return 0.0       # no unit to read the rows with: not this start
        states = await read_states(self.hass, power_sensor, days)
        if not states:
            return 0.0
        # A week of a 1 s sensor is a lot of rows: not on the event loop.
        try:
            return float(await self.hass.async_add_executor_job(
                held_power_from_states, states, power_unit_scale(live),
                dt_util.utcnow().timestamp(), _MAX_PLAUSIBLE_LOAD_W,
            ) or 0.0)
        except Exception as err:  # noqa: BLE001 — a rating never costs a rebuild
            _LOGGER.debug("held-power history for %s failed: %s", power_sensor, err)
            return 0.0

    async def async_seed_ratings_from_history(self) -> None:
        """(#967) The recorder pass, once Home Assistant has started.

        Setup runs the same seeding with the history turned off, so a load
        keeps its persisted rating from the first second. This adds the part
        that needs the database, at a moment where taking a few seconds
        costs nobody their integration.
        """
        self._history_seeds_enabled = True
        try:
            if await self._seed_and_apply_ratings():
                await self._save_storage()
        except Exception as e:  # noqa: BLE001 — a rating never costs a restart
            _LOGGER.debug("rated-power history seed pass failed: %s", e)
