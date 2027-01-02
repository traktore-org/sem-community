"""Solar Energy Management Integration.

This integration provides comprehensive solar energy management with:
- Real-time energy flow monitoring and optimization
- EV charging control with solar priority
- Battery management and discharge protection
- Peak load management and demand control
- Energy dashboard integration
- Sankey flow visualization

Best Practices Implementation:
- Async-first with proper error handling
- Graceful degradation for optional features
- Non-blocking initialization for better startup performance
- Actions registered once, at integration load
- Comprehensive logging and diagnostics
"""

from __future__ import annotations

import json
import logging
import math
import os
import re
from typing import TYPE_CHECKING, Any, Dict, List, Optional, cast
from collections.abc import Collection, Mapping
from datetime import datetime

from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.const import Platform, EVENT_HOMEASSISTANT_STARTED
from homeassistant.core import HomeAssistant, SupportsResponse, callback
from homeassistant.exceptions import ConfigEntryNotReady, HomeAssistantError, ServiceValidationError
from homeassistant.helpers import device_registry as dr, issue_registry as ir
from homeassistant.util import dt as dt_util
import voluptuous as vol
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.typing import ConfigType

from .coordinator.charge_pause import forget_on_mode_write
from .consts.ev_charge_modes import BATTERY_HELP_KEY, apply_user_mode_write   # (#1381 S9)
from .coordinator.install_modules import MODULE_EVIDENCE_KEYS
from .coordinator.home_battery_size import HomeConfig
from .const import (
    BATTERY_FLIP_SENSORS_KEY,
    DOMAIN,
    MIN_PEAK_LIMIT_KW,
    MAX_PEAK_LIMIT_KW,
)
from .consts.core import DEFAULT_LOAD_MANAGEMENT_ENABLED
from .devices.base import CLIMATE_HVAC_MODES
from .coordinator.sensor_reader import GRID_TRIGGER_HINTS, NO_GRID_SOURCE
from .utils.select_option import listed_option
from .utils.own_entity import is_sem_entity  # (#1103)
from .coordinator import SEMCoordinator

if TYPE_CHECKING:
    from .devices.base import ControllableDevice
    from homeassistant.core import ServiceCall, Event
    from .devices.hot_water_controller import HotWaterController
    from .devices.heat_pump_controller import HeatPumpController
    from homeassistant.helpers.entity_registry import EntityRegistry


_LOGGER = logging.getLogger(__name__)


# (#901) ``sem-localize.<lang>.js`` is an ASSET, never a Lovelace resource.
# Since the #738 split, ``sem-localize.js`` is a loader that injects the
# user's own language on demand over ``/local``; the siblings must be copied
# to ``/config/www`` so that fetch resolves, and registered nowhere.
#
# Upgraded installs still carried 15 of them, registered by the pre-#738
# generate_dashboard path and refreshed by nothing (HA-PROD on 2.1.0-beta.5
# had the bundle and the loader at the current version and every sibling
# still pinned at 1.7.6-beta.13). Two costs: the same language table gets
# written from two URLs — the stale resource and the loader's fresh
# injection, last write wins — which is the #240 stale-cache class reopened
# for the siblings; and every registered resource loads at frontend boot, so
# ~1.3 MB of language tables was fetched per page for a user who needs one.
#
# One predicate, used by BOTH registration paths, so neither can re-register
# what the other just swept.
_LOCALIZE_SIBLING_RE = re.compile(r"sem-localize\.[A-Za-z]{2,3}(?:-[A-Za-z]+)?\.js$")


def _is_localize_sibling(name: str) -> bool:
    """True for ``sem-localize.<lang>.js`` — never for the loader itself.

    Accepts a bare filename, a path or a full resource URL with its ``?v=``
    cache-bust suffix, because the two call sites hold different shapes.
    """
    return bool(_LOCALIZE_SIBLING_RE.search(str(name).split("?")[0]))


def _registrable_card_files(fnames: "list[str]") -> "list[str]":
    """The installed card files that may become Lovelace resources."""
    return [f for f in fnames if not _is_localize_sibling(f)]


def _content_hash_cache_bust(card_root: str, base_url: str, version: str) -> str:
    """Compute ``{version}-{sha1(content)[:8]}`` for a dashboard card asset.

    Used by every Lovelace-resource registration path so the ``?v=`` query
    follows file content. A bare timestamp (the previous behaviour) stayed
    constant across rsync deploys and let browsers serve a stale cached
    ``sem-localize.js`` even after the on-disk file was updated — surfacing
    as raw translation keys on the EV charge-mode selector (#301).

    ``base_url`` is the ``/local/custom_components/.../card/<path>`` URL;
    the trailing relative path is resolved against ``card_root`` (the
    deployed copy under ``/config/www/...``). Falls back to a bare
    ``version`` if the file can't be read so a transient disk error still
    busts the cache once and never deregisters a resource.
    """
    import hashlib

    rel = base_url.split("/dashboard/card/", 1)[-1]
    try:
        with open(os.path.join(card_root, rel), "rb") as f:
            return f"{version}-{hashlib.sha1(f.read()).hexdigest()[:8]}"
    except OSError:
        return version


_VERSION_STORE_VERSION = 1
_VERSION_STORE_KEY_PREFIX = "sem_seen_version_"

# #656 — entry_id → the devices detached at unload, parked so
# ``async_remove_entry`` still has something to deactivate. HA runs unload
# FIRST and pops the coordinator out of ``hass.data``, so by remove time there
# is no other way back to the loads SEM is holding. The controller's registry
# is still cleared at unload (the reload-leak contract); only the detached
# device objects live here. A reload drops the stash in ``async_setup_entry``
# without deactivating anything.
_PENDING_LOAD_TEARDOWN: Dict[str, List["ControllableDevice"]] = {}

#: (#1523) How many setups of an entry failed in a row. Home Assistant tries
#: a failed setup again and again; the first failure is an error with its
#: traceback, a failure after it is a debug line, and the setup that works
#: says once that SEM is back. ``_note_setup_failure`` / ``_note_setup_ok``.
_SETUP_FAILURES: Dict[str, int] = {}
#: (review) what the last loud line said, per entry: a retry that fails for
#: a NEW reason is loud again (a reload after a changed setting can fail
#: differently, and a debug line is no answer to that).
_SETUP_FAILURE_SAID: Dict[str, str] = {}


def _note_setup_failure(entry_id: str, what: str, err: BaseException) -> None:
    """Log a failed setup: loudly the first time and whenever the reason
    changes, quietly on a retry of the same failure."""
    tries = _SETUP_FAILURES.get(entry_id, 0) + 1
    _SETUP_FAILURES[entry_id] = tries
    said = f"{what}: {type(err).__name__}: {err}"
    if tries == 1 or _SETUP_FAILURE_SAID.get(entry_id) != said:
        _SETUP_FAILURE_SAID[entry_id] = said
        _LOGGER.error("%s: %s", what, err, exc_info=True)
    else:
        _LOGGER.debug("%s (try %d): %s", what, tries, err)


def _note_setup_ok(entry_id: str) -> None:
    """Say once that SEM started after failed tries."""
    tries = _SETUP_FAILURES.pop(entry_id, 0)
    _SETUP_FAILURE_SAID.pop(entry_id, None)
    if tries:
        _LOGGER.info("SEM started after %d failed setup(s)", tries)

# (#949, #1529) Same shape, for a cap the removed charge pacing left on the
# inverter's charge-power limit and SEM has not put back yet
# (``coordinator/retired_charge_cap.py``): ``(entity_id, watts, store)``
# parked at unload and either replayed by ``async_remove_entry`` or dropped
# by the next ``async_setup_entry``. A removed entry has no next start to
# put it back, so without this the limit keeps SEM's cap for good.
_PENDING_CHARGE_CAP_PUT_BACK: Dict[str, tuple[Any, ...]] = {}
#: (#955) entry_id -> {battery_id: release recipe} stashed by unload for a
#: removal, exactly like the tuple above; a reload never pops it and
#: the next setup clears it.
_PENDING_EXPORT_RELEASE: dict[str, Any] = {}

# (#935) And the same for a wallbox SEM parked: the box holds a standing "no"
# — disabled contactor, 0 A stored, a persisted dead-man failsafe — which is
# the point while SEM is away for a moment, and abandonment once SEM is gone.
_PENDING_CHARGER_RELEASE: Dict[str, List[Any]] = {}


async def _maybe_emit_upgrade_notification(hass: HomeAssistant, entry: SEMConfigEntry) -> None:
    """Fire a one-shot persistent notification when SEM has upgraded.

    Compares the integration's current ``manifest.json`` version to a
    locally-stored "last seen" version from ``hass.helpers.storage.Store``
    (per config entry). On version change — and only on change — emits
    a persistent notification telling the user to hard-refresh the
    browser. First install is silent (stored=None → record current,
    skip notify) so the user doesn't see an upgrade banner on day one.

    The notification message names the specific cache-bust failure
    mode (raw translation keys like ``today_plan_title`` showing in
    the dashboard) so the user can correlate what they see with the
    advice to hard-refresh.

    Failure of any sub-step (Store read/write, ``async_get_integration``,
    notification service call) is non-fatal — the caller wraps this in
    a ``try/except`` because a transient frontend issue should never
    block coordinator setup. We log at DEBUG so a healthy install
    stays quiet.
    """
    from homeassistant.helpers.storage import Store
    from homeassistant.loader import async_get_integration

    integration = await async_get_integration(hass, DOMAIN)
    current_version = str(integration.version or "unknown")

    store: Store[dict[str, Any]]
    store = Store(
        hass,
        _VERSION_STORE_VERSION,
        f"{_VERSION_STORE_KEY_PREFIX}{entry.entry_id}",
    )
    stored = await store.async_load() or {}
    previous_version = stored.get("version")

    if previous_version == current_version:
        return  # No change.

    # Record the new version regardless of whether we notify, so the
    # next setup compares against today's version.
    await store.async_save({"version": current_version})

    if not previous_version:
        # First install — silent record.
        return

    # Upgrade path — fire the one-shot notification.
    await hass.services.async_call(
        "persistent_notification",
        "create",
        {
            "title": f"SEM updated to v{current_version}",
            "message": (
                f"Solar Energy Management was upgraded from "
                f"v{previous_version} to v{current_version}.\n\n"
                "**Please hard-refresh your browser** "
                "(Ctrl+Shift+R on Windows/Linux, Cmd+Shift+R on Mac, "
                "or Shift+reload on the HA companion app) so the "
                "updated dashboard cards and translations load.\n\n"
                "Without a hard refresh you may see raw translation "
                "keys (e.g. `today_plan_title`, `charge_mode_off`) "
                "in some cards — that's HA's frontend bootstrap "
                "loading from cache and not picking up the new "
                "asset URLs.\n\n"
                "[CHANGELOG]"
                "(https://github.com/traktore-org/sem-community/"
                "blob/main/CHANGELOG.md)"
            ),
            "notification_id": (
                f"sem_upgrade_{current_version.replace('.', '_')}"
            ),
        },
        blocking=False,
    )
    _LOGGER.info(
        "SEM upgraded from v%s to v%s — emitted hard-refresh notification.",
        previous_version, current_version,
    )


class _SEMYAMLModeSkip(Exception):
    """Sentinel: bail out of the Lovelace resource registration block
    when the user is running YAML-mode Lovelace (#283). YAML-mode
    resources are read-only; the user has to add SEM's bundle to
    ``configuration.yaml`` themselves. Logged with the exact URLs above
    the raise; the outer ``except`` clause swallows this quietly so it
    doesn't get reported as a generic "could not register" warning."""


type SEMConfigEntry = ConfigEntry[SEMCoordinator]

# (#1523) SEM is set up from the UI only; ``async_setup`` registers actions.
CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

PLATFORMS: list[Platform] = [
    Platform.SENSOR,
    Platform.SWITCH,
    Platform.NUMBER,
    Platform.BINARY_SENSOR,
    Platform.SELECT,
    Platform.BUTTON,
    Platform.TIME,
]


# ─────────────────────────────────────────────────────────────────────
# set_option helpers (#462/#464)
# ─────────────────────────────────────────────────────────────────────

# Structural option keys — changes to these require re-instantiating
# controllers because they wire SEM to HA entities. Everything else
# (modes, thresholds, targets, tunables) is read each cycle from
# coordinator.config and can be hot-swapped without a reload.
#
# Conservative on ``ev_chargers``: any change to the list shape
# (charger added/removed/per-charger entity rewired) needs a reload
# so the actuator bindings get refreshed. Per-charger tunables inside
# the list (charge_mode, target_soc, daily_ev_target) go through the
# select.py / number.py paths instead of set_option, so they don't
# hit this list.
# #485 G5: how long an armed reload-skip snapshot stays valid. The
# listener fires within milliseconds of the runtime write that armed
# it; anything older is a leftover that must not mask a real reload.
_SKIP_RELOAD_SNAPSHOT_TTL_S = 60.0

_SET_OPTION_STRUCTURAL_KEYS: frozenset[str] = frozenset({
    # (#1040) Calendar mode's Schedule helper — read when the tariff
    # provider is built, so a change must reload.
    "tariff_schedule_entity",
    # #529: manual override for the battery SOC sensor when autodetect can't
    # reach it (SOC on a different device than the power sensor, or a generic
    # template helper). Read at SensorReader construction → must reload.
    "battery_soc_sensor",
    # #592/#597 — the solar/battery/grid POWER sensor overrides are read at
    # SensorReader construction too (same as battery_soc_sensor), so a
    # set_option change must reload for it to take effect; without this the
    # override only applied on the next full restart.
    "solar_production_sensor", "battery_power_sensor", "grid_power_sensor",
    # (#891) the fourth source. It also decides whether the two house-meter
    # SENSORS exist at all, so naming one has to reload or the entities do
    # not appear until the next restart.
    "house_power_sensor",
    # #593: hardware battery lifetime-cycle sensor (preferred over the estimate).
    "battery_cycles_sensor",
    "heat_pump_relay1_entity", "heat_pump_relay2_entity",
    # (#801) the ON/OFF values of a text/number/select contact — read at
    # controller construction, so a change must reload like the entity itself.
    "heat_pump_relay1_on_value", "heat_pump_relay1_off_value",
    "heat_pump_relay2_on_value", "heat_pump_relay2_off_value",
    "heat_pump_climate_entity", "heat_pump_power_sensor",
    "heat_pump_temperature_sensor",
    # #600 — load-device kWh energy counters (derive power when no power sensor);
    # read at controller construction → reload on change.
    "heat_pump_energy_sensor", "hot_water_energy_sensor",
    # (#1081) the heat meter — set on the controller at construction
    "heat_pump_heat_energy_sensor",
    # #602 — heat pump / hot water rated power (W), read at controller
    # construction; was config-flow-only, now settable from the dashboard.
    "heat_pump_rated_power", "hot_water_rated_power",
    # #523: read at HeatPumpController construction, so a change must reload
    # to rebuild the controller with the new relay polarity.
    "heat_pump_invert_sg_ready",
    # (#812) the pump's own tariff and meter — read at controller
    # construction, and they decide whether its cost sensor exists.
    "heat_pump_tariff_rate", "heat_pump_tariff_entity",
    "heat_pump_tariff_meter",
    "hot_water_entity", "hot_water_power_sensor",
    "hot_water_temperature_sensor",
    "ev_chargers",
    # #523 Tier 3: the forced-discharge entity is read at battery-adapter
    # construction, so changing it must reload to rebuild the adapter.
    "battery_force_discharge_control_entity",
    # #528: the discharge-LIMIT control entity (battery protection) is read
    # from the coordinator's config snapshot, so a change must reload to take
    # effect (the snapshot is rebuilt on reload).
    "battery_discharge_control_entity",
    # #528: the discharge-protection toggle has no runtime switch entity, so a
    # set_option would otherwise hit the "unrouted → reload" path silently.
    # Declare it structural so the reload is explicit (decide_battery reads it
    # from the config snapshot, which is rebuilt on reload). Rarely changed.
    "battery_discharge_protection_enabled",
    # #523 multi-battery: per-battery control-entity lists are read at
    # adapter construction too, so a change must reload.
    "battery_force_discharge_entities",
    "battery_discharge_control_entities",
    # (#1166) the pack's own end-of-charge level is read from the config
    # snapshot, which only a reload rebuilds — shared and per battery.
    "battery_charge_end_soc_entity",
    "battery_charge_end_soc_entities",
    # (#1358) the inverter's own end-of-discharge level, read the same way
    "battery_discharge_end_soc_entity",
    # #523 Sessy / AC-coupled: per-battery power-strategy selects, also read
    # at adapter construction.
    "battery_strategy_entities",
    "battery_strategy_control_entity",
    # (#1346) the select that starts a grid charge and its charge option —
    # read at adapter construction like the entities above.
    "battery_charge_select_entity",
    "battery_charge_select_option",
    # (#1362) the select that holds the battery (no discharge-limit number)
    # and its hold option — read at adapter construction too.
    "battery_hold_select_entity",
    "battery_hold_select_option",
    # (#1362) the charge switch and target, set in the card: read at adapter
    # construction too. (The target is also in MODULE_EVIDENCE_KEYS; the
    # card/backend parity test reads this literal only.)
    "battery_force_charge_switch",
    "battery_target_soc_entity",
    # #523 AC-coupled bidirectional setpoint (charge = negative on the
    # force-discharge entity) — read at adapter construction.
    "battery_setpoint_bidirectional",
    # (#809/#869) the setpoint model and its direction select — read at
    # adapter construction like the flag above.
    "battery_setpoint_model",
    "battery_power_direction_entity",
    "battery_direction_discharge_value",
    "battery_direction_charge_value",
    # (#923) ...plus every module wiring key the install-modules oracle
    # reads (MODULE_EVIDENCE_KEYS, joined below): setting one through
    # set_option must reload, or the module's entities wait for the next
    # restart. Joined from the oracle, not listed here, so the two cannot
    # drift — and so this file never names a key it must not write (#845).
}) | MODULE_EVIDENCE_KEYS


def _sem_entry(hass: HomeAssistant, entry_id: str | None = None) -> SEMConfigEntry:
    """(#1523) The SEM config entry an action is for, found when the action
    is called: the one named by ``entry_id``, or the only one.

    Loaded or not. An action that only reads or writes the entry also works
    on one that did not start, which is how a wrong option is put right.
    """
    entries = hass.config_entries.async_entries(DOMAIN)
    if not entries:
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="set_option_no_entry",
        )
    if not entry_id:
        return entries[0]
    for entry in entries:
        if entry.entry_id == entry_id:
            return entry
    raise ServiceValidationError(
        translation_domain=DOMAIN,
        translation_key="energy_setup_unknown_entry",
        translation_placeholders={"entry_id": str(entry_id)},
    )


def _loaded_entry(
    hass: HomeAssistant, entry_id: str | None = None,
) -> SEMConfigEntry:
    """(#1523) The SEM entry an action is for, and it is running.

    Raises a translated error when SEM is not set up or is not running.
    """
    entry = _sem_entry(hass, entry_id)
    if (entry.state is not ConfigEntryState.LOADED
            or getattr(entry, "runtime_data", None) is None):
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="entry_not_loaded",
        )
    return entry


def _loaded_coordinator(
    hass: HomeAssistant, entry_id: str | None = None,
) -> SEMCoordinator:
    """(#1523) The coordinator of the loaded SEM entry, found when the
    action is called. The actions are registered once, in ``async_setup``,
    so no handler holds a coordinator: one from before a reload is gone.
    """
    return _loaded_entry(hass, entry_id).runtime_data


def _require_load_manager(coordinator: Any) -> Any:
    """(#913) The load manager, or the honest reason there is none.

    Four service handlers used to gate on ``coordinator._load_manager`` and
    answer "not initialized — wait" when it was None. Since #897 it is None
    BY DEFAULT: load management ships off, so the sentence blamed the clock
    for a setting, and for two of the four handlers the gate tested the
    wrong precondition altogether (their own branch never touched the
    manager). This helper exists for the two that genuinely need it, and
    it says which of the two things is actually true.
    """
    lm = getattr(coordinator, "_load_manager", None)
    if lm is not None:
        return lm
    enabled = bool(coordinator.config.get(
        "load_management_enabled", DEFAULT_LOAD_MANAGEMENT_ENABLED))
    if not enabled:
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="load_management_disabled",
        )
    raise HomeAssistantError(
        translation_domain=DOMAIN,
        translation_key="load_management_failed_to_start",
    )


def _warn_missing_charger_entities(hass: HomeAssistant, charger_name: str, charger_id: str, to_check: tuple[tuple[str, Any | None], ...],
                                   charger_service: Any = None) -> list[tuple[Any, Any]]:
    """Warn about configured charger entity_ids absent from the state
    registry — DEFERRED past HA's warm-up (#763 beta.7).

    At SEM's setup many upstream integrations have not loaded yet; the
    old registration-time check declared onkelfu's (perfectly healthy)
    wallbox switch missing and sent the diagnosis down a dead end. Run
    after warm-up: entities still missing warn exactly as before —
    that's the real #315/#357/#462 symptom — and entities that appeared
    in the meantime log the recovery at DEBUG only. Returns the
    still-missing pairs.

    (#991) One of those entities is not like the others. The current
    control entity is how SEM commands a `number`-driven charger, and the
    only thing that can stand in for it is a brand ``charger_service``;
    with neither there is no way to set this charger's current at all — and
    a fallback that has nowhere to fall is an error, not a line in a list.
    This is the honest place to say so: past warm-up the absence is a FACT,
    where the same read at registration would have been a warm-up artefact
    (the defect this issue is about).

    "Has a service" is not the same question as "has a fallback". An
    ENTITY-PLATFORM service (`number.set_value` and its `input_number` /
    `select` twins, #462 / #485 K1) is not its own transport: it writes
    THROUGH ``ev_current_control_entity or ev_charger_service_entity_id``,
    current entity first. So when the current entity is the thing that
    vanished, such a service falls exactly where the entity did — it is not
    an alternative and must not buy silence here.
    """
    missing = []
    for _attr, _eid in to_check:
        if not _eid:
            continue
        if hass.states.get(_eid) is None:
            missing.append((_attr, _eid))
    # (#991) No current entity and nothing that can stand in for it = no
    # control method. Said before the generic warning so the ERROR is the
    # first thing in the log.
    _svc = str(charger_service or "").strip().lower()
    _svc_is_own_transport = bool(_svc) and not (
        "." in _svc
        and _svc.split(".", 1)[0] in ("number", "input_number", "select")
    )
    _no_control = (
        any(_attr == "ev_current_control_entity" for _attr, _ in missing)
        and not _svc_is_own_transport
    )
    if _no_control:
        _LOGGER.error(
            "EV charger '%s' (%s): its current control entity (%s) is "
            "missing past warm-up and there is no charger service that "
            "could stand in for it (configured: %s) — SEM has NO way to set "
            "this charger's current and will not throttle it. Check the "
            "entity ID, or configure a brand charger service as the "
            "fallback.",
            charger_name, charger_id,
            ", ".join(e for a, e in missing
                      if a == "ev_current_control_entity"),
            charger_service or "none",
        )
    if missing:
        _LOGGER.warning(
            "EV charger '%s' (%s): %d configured entity ID(s) "
            "missing from HA's state registry — SEM commands to "
            "these silently no-op. Likely cause: the upstream "
            "integration renamed entities after a version upgrade "
            "(common with Wallbox/KEBA/Easee on HA core upgrades). "
            "Affected: %s",
            charger_name, charger_id, len(missing),
            ", ".join(f"{a}={e}" for a, e in missing),
        )
    else:
        _LOGGER.debug(
            "EV charger '%s' (%s): all configured entity IDs present "
            "after warm-up", charger_name, charger_id,
        )
    return missing


def build_welcome_message(
    config: dict[str, Any], presence: Any = None, dashboard_path: str | None = "sem-next",
) -> str:
    """The first-run checklist, describing THIS install (#805 fix 2).

    The old text told everyone to "pick an EV charge mode on the EV tab",
    but #595 removes that tab when no charger is configured — so the one
    reader who most needed guidance (owns a wallbox, hasn't told SEM about
    it) was pointed into a void and concluded the controls were missing
    (#803, they uninstalled). Every line here is either about something
    this install HAS, or an invitation to add what it lacks.

    It also states plainly what SEM will and will not touch. The previous
    wording promised "sensible defaults" while SEM was about to manage
    auto-discovered devices; since #805 those are monitor-only, and saying
    so is how the user can consent to it.

    (#923) Both answers come from the install-modules oracle: the EV line
    from ``has_managed_charger`` (the #595 tab rule), the battery line from
    the setup verdict — PRESENT only, because an UNKNOWN battery must be
    invited, not sent to a tab.
    """
    from .coordinator.install_modules import (
        Module, Presence, has_managed_charger, module_verdict,
    )
    if presence is None:
        presence = module_verdict(config, None, False)
    has_ev = has_managed_charger(config)
    has_battery = presence.get(Module.BATTERY) is Presence.PRESENT

    lines = ["1. Confirm solar is reporting on the Energy tab"]
    if has_ev:
        lines.append("2. Pick a charge mode on the Devices screen "
                     "(solar only, min + solar, solar + cheap, always max)")
    else:
        lines.append("2. Add your EV charger to let SEM manage charging — "
                     "Settings → Devices & Services → SEM → Configure. "
                     "Until then SEM leaves it alone.")
    if has_battery:
        lines.append("3. Set your battery reserve on the Devices screen")
    else:
        lines.append("3. Add your home battery, if you have one — "
                     "same Configure screen")

    return (
        "👋 Welcome! Your SEM dashboard is ready at "
        f"[Open the SEM Dashboard]({f'/{dashboard_path}/now' if dashboard_path else '/'}).\n\n"
        "**First-day checklist:**\n"
        + "\n".join(lines)
        + "\n\n**What SEM does right now:** it watches, and it controls "
          "only what you have configured. Devices it discovers on its own "
          "are set to *monitor* until you give them a mode in the device "
          "list — nothing gets switched behind your back."
    )


# (#805) What "looks like a car charger" means when SEM has to guess.
# Word-ish matching on purpose: a bare substring test turns the guess into
# noise (#781 — "charge" would fire on recharge_reminder), so a marker must
# sit on a word boundary of the object_id.
CHARGER_NAME_MARKERS = (
    "wallbox", "keba", "easee", "goe", "go_e", "echarger", "evse",
    "zaptec", "ladefreigabe", "ladestrom", "chargepoint", "openevse",
    "openwb", "heidelberg", "peblar", "charger",
)


def charger_shaped_devices(entity_ids: list[str]) -> list[Any]:
    """Entity ids that look like an EV charger (#805).

    A guess, and labelled as one wherever its result is shown: the point is
    to turn an invisible import into an offer the user can accept or ignore,
    never to act on the guess.
    """
    import re

    out = []
    for eid in entity_ids or []:
        obj = str(eid).split(".", 1)[-1].lower()
        words = [w for w in re.split(r"[^a-z0-9]+", obj) if w]
        if any(m in words or any(w.startswith(m) and len(w) - len(m) <= 2
                                 for w in words)
               for m in CHARGER_NAME_MARKERS):
            out.append(eid)
    return out


def unmanaged_charger_repair(config: dict[str, Any], candidates: list[Any]) -> dict[str, Collection[str]] | None:
    """Should SEM raise "found a charger it does not manage"? (#805)

    Replaces the blanket ``ev_charger_not_configured`` repair, which fired
    for every install without a charger — including solar-only homes that
    own no car — and named nothing. This one fires only when discovery
    actually found something charger-shaped, and says WHICH device, which
    is the line that would have prevented #803.

    Returns the repair's translation payload, or None for silence.
    """
    if config.get("ev_chargers") or config.get("ev_charging_power_sensor") \
            or config.get("ev_connected_sensor"):
        return None
    if not candidates:
        return None
    return {
        "translation_key": "unmanaged_charger_found",
        "placeholders": {"name": candidates[0], "count": str(len(candidates))},
    }


def yaml_mode_repair(yaml_mode: bool, urls: list[str]) -> dict[str, Any] | None:
    """(#799) Should SEM raise "your Lovelace is YAML-mode"?

    #283 detected the case and logged the resource URLs — but a log line
    is not a surface: the reporter met a dashboard full of Configuration
    Error cards, reinstalled twice, and only recovered by finding that one
    WARNING himself. The Repair says the same thing where a user looks,
    with the block to paste.

    Returns the repair's translation payload, or None for silence.
    """
    if not yaml_mode or not urls:
        return None
    block = "\n".join(f"  - url: {u}\n    type: module" for u in urls)
    return {
        "translation_key": "lovelace_yaml_mode",
        "placeholders": {"resources": block},
    }


def _coerce_switch_on(value: Any) -> bool:
    """Interpret a set_option value as a switch on/off intent.

    YAML service data arrives as strings — plain truthiness turned
    ``"off"`` / ``"false"`` / ``"0"`` into turn_on (#485 G3).
    """
    if isinstance(value, str):
        return value.strip().lower() not in ("", "0", "false", "off", "no")
    return bool(value)


def chargers_without(
    data_chargers: list[Any] | None, opts_chargers: list[Any] | None, charger_id: str,
) -> tuple[Any, ...]:
    """(#1054 follow-up) Both charger stores without ``charger_id``.

    Returns ``(data, options)``. A store that did not hold the id is handed
    back as the SAME object (so a caller can tell "nothing to write"); an
    absent store (``None``) stays absent. Pure."""
    def _drop(lst: list[Any] | None) -> list[Any] | None:
        if lst is None:
            return None
        if not any(isinstance(c, dict) and c.get("id") == charger_id for c in lst):
            return lst
        return [c for c in lst if not (isinstance(c, dict) and c.get("id") == charger_id)]
    return _drop(data_chargers), _drop(opts_chargers)


def _phase_values_refusal(hass: HomeAssistant, existing: list[Any], merged: list[Any]) -> str | None:
    """(#1412) Why this save of ``ev_chargers`` must be refused, or None: a
    charger's 1-phase or 3-phase value, changed by this save, does not fit
    the number entity it is written to.

    ``set_option`` is the dashboard's write path, and the dashboard saved
    the two values unchecked (1000 and 4000 for a number that runs from 0
    to 32). The check is the forms' own (``changed_switch_values_problem``),
    asked per charger against its stored row, so one field at a time can be
    put right while the other is still wrong.
    """
    from .coordinator.ev_phases import changed_switch_values_problem

    states = getattr(hass, "states", None)
    if states is None:
        return None
    before = {str(c.get("id")): c for c in (existing or [])
              if isinstance(c, dict)}
    for row in merged or []:
        if not isinstance(row, dict):
            continue
        problem = changed_switch_values_problem(
            states.get, before.get(str(row.get("id")), {}), row)
        if problem:
            return problem
    return None


def _merge_ev_chargers_by_id(existing: list[Any], incoming: list[Any]) -> list[Any]:
    """Merge an ``ev_chargers`` list by ``id`` rather than full-replace.

    (#1054) One charger per device is decided in ONE place: the charger
    refs (``charger_refs.apply_legacy_edit``) at the next start. This merge
    only keeps siblings — it no longer folds or displaces by guess.

    Built for the set_option service path so a partial submit from the
    Config card (one charger's worth of fields) can never drop sibling
    chargers from the persisted state — the bug class behind #464.

    Contract:

    * Each entry in ``incoming`` is merged INTO the matching entry in
      ``existing`` by ``id``, with incoming fields winning. Fields
      present in the existing entry but absent from the incoming entry
      are preserved (no key is silently removed) — with ONE exception:
      an incoming ``charge_mode`` other than ``off`` drops the (#980)
      pause record, ``pause_charging_until`` / ``pause_resume_mode``. A
      pause is Off; a charger written into another mode carries none.
    * Existing chargers whose ``id`` is NOT in the incoming list are
      kept verbatim. This is the actual fix for the cross-talk: a
      one-charger update never affects siblings.
    * Incoming chargers without a matching existing ``id`` (a fresh
      add) are appended verbatim.
    * Non-dict entries on either side are skipped (defensive).
    * Output preserves the existing order; new chargers are appended.

    Pure function — no I/O, no HA dependencies. Tested in
    ``tests/test_set_option_smart_merge.py``.
    """
    incoming_by_id: dict[str, dict[str, Any]] = {}
    new_ids: list[str] = []
    existing_ids = {
        c.get("id") for c in (existing or []) if isinstance(c, dict)
    }
    for inc in incoming or []:
        if not isinstance(inc, dict):
            continue
        cid = inc.get("id")
        if not cid:
            # Id-less entries are untargetable ghosts: per-charger writes
            # match on ``id``, and at registration a ghost gets assigned a
            # positional ``ev_charger_<idx>`` id that can collide with a
            # real sibling. The Config card's nested editors used to
            # materialize such entries (``newChargers[idx] = {}``) — drop
            # them instead of appending.
            _LOGGER.warning(
                "Dropping id-less ev_chargers entry from merge: %s",
                dict(inc),
            )
            continue
        if cid in incoming_by_id:
            incoming_by_id[cid].update(inc)
        else:
            incoming_by_id[cid] = dict(inc)
            if cid not in existing_ids:
                new_ids.append(cid)

    # EXISTING order is the output order (#485 G2): charger list order
    # is load-bearing — index 0 is the fleet primary for the strategy
    # sensors and default surplus priorities derive from the position.
    # The previous incoming-first iteration let a partial submit (or
    # the setup-time heal, whose ``incoming`` is the poisoned options
    # list) silently reorder the fleet.
    merged: list[dict[str, Any]] = []
    merged_ids: set[str] = set()
    for c in existing or []:
        if not isinstance(c, dict):
            continue
        cid = c.get("id")
        if not cid or cid in merged_ids:
            continue
        base = dict(c)
        if cid in incoming_by_id:
            inc = dict(incoming_by_id[cid])
            # (#1381 S9) the mode pair is written through the one helper,
            # which reads the charger's state BEFORE the write
            mode_keys = [k for k in ("charge_mode", BATTERY_HELP_KEY) if k in inc]
            pending = {k: inc.pop(k) for k in mode_keys}
            base.update(inc)
            for k in mode_keys:
                apply_user_mode_write(base, k, pending[k])
            if "charge_mode" in pending:
                forget_on_mode_write(base, "charge_mode", base.get("charge_mode"))
        merged.append(base)
        merged_ids.add(cid)
    for cid in new_ids:
        fresh = dict(incoming_by_id[cid])
        for k in ("charge_mode", BATTERY_HELP_KEY):     # (#1381 S9)
            if k in fresh:
                apply_user_mode_write(fresh, k, fresh[k])
        forget_on_mode_write(fresh, "charge_mode", fresh.get("charge_mode"))
        merged.append(fresh)
    return merged


def persist_per_charger_option(
    hass: HomeAssistant, entry: Any, coordinator: Any, charger_id: str, key: str, value: str | float,
    by_owner: bool = False,
) -> None:
    """Persist ONE per-charger option without an integration reload.

    * (#1321) ``by_owner`` also stores ``<key>_by_owner`` so a value that
      equals the factory default still reads as the owner's after a restart.

    Single write path for every per-charger entity platform (#485 K2 —
    select/number/time each carried a ~30-line copy of this hardening,
    and the time.py copy was missed by the original #469 patch round,
    clobbering ev_chargers until v1.7.3-beta.5):

    * Copies charger dicts — in-place mutation leaves entry.options
      unchanged, so async_update_entry never persists (#245).
    * Falls back to ``entry.data.ev_chargers`` when options lacks the
      key — otherwise ``[]`` is written back and the ``{**data,
      **options}`` merge hides every charger on the next reload.
    * Recovers THIS charger from entry.data when a partially poisoned
      options list dropped its id (#462/#464) instead of silently
      no-op'ing the write.
    * Mirrors into ``coordinator.config`` and arms the reload-skip
      snapshot before the entry write.
    * (#980) A ``charge_mode`` other than ``off`` drops the pause record in
      the same write — ``charge_pause.forget_on_mode_write``, the one rule
      both config writers apply (see ``_merge_ev_chargers_by_id``).
    """
    new_options = {**(entry.options or {})}
    data_chargers = (entry.data or {}).get("ev_chargers") or []
    source_chargers = new_options.get("ev_chargers") or data_chargers
    ev_chargers = [dict(c) for c in source_chargers if isinstance(c, dict)]
    for charger in ev_chargers:
        if charger.get("id") == charger_id:
            # (#1381 S9) a user mode / the battery-help switch become the
            # stored strategy pair here, the one write path entities share
            apply_user_mode_write(charger, key, value)
            if by_owner:
                charger[f"{key}_by_owner"] = True
            forget_on_mode_write(charger, key, charger.get(key))    # (#980)
            break
    else:
        recovered: dict[str, Any]
        recovered = next(
            (dict(c) for c in data_chargers
             if isinstance(c, dict) and c.get("id") == charger_id),
            {"id": charger_id},
        )
        apply_user_mode_write(recovered, key, value)     # (#1381 S9)
        if by_owner:
            recovered[f"{key}_by_owner"] = True
        forget_on_mode_write(recovered, key, recovered.get(key))      # (#980)
        ev_chargers.append(recovered)
        _LOGGER.warning(
            "Charger '%s' was missing from the stored ev_chargers list "
            "(ids: %s) — recovered it from entry.data so the %s write "
            "isn't lost",
            charger_id,
            [c.get("id") for c in ev_chargers[:-1]],
            key,
        )
    new_options["ev_chargers"] = ev_chargers
    if isinstance(getattr(coordinator, "config", None), dict):
        coordinator.config.update({**(entry.data or {}), **new_options})
        _refresh_runtime_config(coordinator)  # #547: apply without reload
    coordinator._skip_options_reload = new_options
    hass.config_entries.async_update_entry(entry, options=new_options)


def _refresh_runtime_config(coordinator: Any) -> None:
    """Push construction-cached scalars into live controllers (#547).

    The ``persist_*`` writers update ``coordinator.config`` in place and arm
    ``_skip_options_reload`` so the entry write does NOT trigger a reload —
    which means any knob cached on a controller at construction would stay
    stale until a manual reload. Mirror ``async_update_config``'s refresh so
    those no-reload writes apply immediately too. Defensive: never let a
    refresh hiccup break the option persist itself.
    """

    # (#637) a changed mobile_notification_service must re-run service
    # detection — the notifier caches validation on first send (#47).
    _nm = getattr(coordinator, "_notification_manager", None)
    if _nm is not None:
        _nm._mobile_service_checked = False
    fn = getattr(coordinator, "refresh_runtime_config", None)
    if callable(fn):
        try:
            fn()
        except Exception:  # noqa: BLE001 — refresh must never break persist
            _LOGGER.debug("refresh_runtime_config failed", exc_info=True)


def _seed_legionella_time(coordinator: Any, hw_device: HotWaterController) -> None:
    """(#640) Seed the hot-water legionella timestamp AT registration.

    The old first-refresh restore ran BEFORE the device was registered —
    always a no-op — so a None timestamp read as 999 h overdue and every
    restart forced a grid-powered 65°C disinfection cycle (audit class 14).
    Stored time → restore; fresh install / unparsable → seed NOW so the
    first cycle is ~interval_hours away, not immediate. Idempotent across
    reloads (re-seeds from the same persisted value)."""
    from homeassistant.util import dt as dt_util
    try:
        stored = coordinator._storage.get_legionella_time() \
            if getattr(coordinator, "_storage", None) else None
        ts = dt_util.parse_datetime(stored) if stored else None
        hw_device.record_legionella_cycle(ts or dt_util.now())
        # (#1368) how long its last run took times the next cheap start
        try:
            hw_device._legionella_last_run_h = coordinator._storage.get_legionella_run_hours()
        except Exception:  # noqa: BLE001 — not stored: the default
            pass
    except (ValueError, TypeError):
        hw_device.record_legionella_cycle(dt_util.now())


def _seed_step_down(coordinator: Any, hp_device: HeatPumpController) -> None:
    """(#1323) Re-own a heat pump's step-down across a reload or restart."""
    try:
        storage = getattr(coordinator, "_storage", None)
        memo = (storage.get_step_down_state() if storage else {}).get(
            str(hp_device.device_id))
        if memo:
            hp_device.restore_step_down(memo)
    except Exception:  # noqa: BLE001 — a missing memo never costs a setup
        _LOGGER.debug("step-down restore skipped", exc_info=True)


def persist_global_option(hass: HomeAssistant, entry: Any, coordinator: Any, key: str, value: str | float | bool) -> None:
    """Persist ONE scalar option key without an integration reload (#523).

    Used by the SINGLE-battery mode/reserve entities (``select.sem_battery_mode``
    / ``number.sem_battery_reserve_soc``), which write the global
    ``battery_mode`` / ``battery_reserve_soc`` keys rather than the per-battery
    list. Same no-reload contract as the per-charger / per-battery paths.
    """
    new_options = {**(entry.options or {})}
    new_options[key] = value
    if isinstance(getattr(coordinator, "config", None), dict):
        coordinator.config.update({**(entry.data or {}), **new_options})
        _refresh_runtime_config(coordinator)  # #547: apply without reload
    coordinator._skip_options_reload = new_options
    hass.config_entries.async_update_entry(entry, options=new_options)


def persist_per_battery_option(
    hass: HomeAssistant, entry: SEMConfigEntry | ConfigEntry, coordinator: Any, idx: int, list_key: str, value: str | float, count: int,
    *, read_units: Any = None,
) -> None:
    """Persist ONE per-battery option without an integration reload (#523).

    The battery-side mirror of :func:`persist_per_charger_option`, but
    POSITIONAL — per-battery control lives in idx-aligned list keys
    (``battery_modes`` / ``battery_reserve_socs``) parallel to the Energy
    Dashboard ``battery_power_list`` order, not an id-keyed dict list. The
    list is padded to ``count`` so a write to battery 2 never drops
    battery 1, and the no-reload contract (copy options, mirror into
    ``coordinator.config``, arm the reload-skip snapshot) matches the
    charger path so a live mode flip doesn't bounce the integration.

    (#1204) ``idx`` is a place in the battery order ``read_units``: for a
    Mode select or reserve number the order it was built for
    (``battery_control_units``); None for today's order (SEM's own write).
    The batteries may have changed since the control was built (the reload
    is due), so the value goes to that battery's slot today. A battery that
    is gone takes no write.
    """
    from .coordinator.battery_controls import put_battery_slot
    new_options = {**(entry.options or cast("dict[str, Any]", {}))}
    saved = {**(entry.data or cast("dict[str, Any]", {})), **new_options}
    if not isinstance(new_options.get(list_key), list):
        saved[list_key] = (entry.data or cast("dict[str, Any]", {})).get(list_key)
    if not 0 <= idx:
        return
    try:
        lst = put_battery_slot(saved, list_key, idx, value, read_units)
    except LookupError:
        raise ServiceValidationError(
            translation_domain=DOMAIN, translation_key="battery_list_changed",
        ) from None
    while len(lst) < count:
        lst.append(None)
    new_options[list_key] = lst
    if isinstance(getattr(coordinator, "config", None), dict):
        coordinator.config.update({**(entry.data or cast("dict[str, Any]", {})), **new_options})
        _refresh_runtime_config(coordinator)  # #547: apply without reload
    coordinator._skip_options_reload = new_options
    hass.config_entries.async_update_entry(entry, options=new_options)


def _heal_ev_chargers_options(
    data_chargers: list[Any] | None, opts_chargers: list[Any] | None,
) -> list[Any] | None:
    """Reconcile a poisoned ``entry.options.ev_chargers`` against entry.data.

    v1.7.2 through v1.7.3-beta.3 builds could corrupt the options-side
    charger list in several ways: the naive set_option full-replace from a
    stale Config-card cache (#464), the pre-#469 ``[]`` clobber in the
    per-charger select/number writers, the pre-beta.4 smart-merge
    fall-through, and the setup-time auto-discovery reseed that plants a
    single ``id: "ev_charger"`` entry when the merged list comes up empty.
    Once poisoned, the merge ``{**data, **options}`` hides data-side
    chargers forever and per-charger writes for the missing ids silently
    no-op — the "charger 2 does nothing" symptom (#462/#464).

    Heals by union-by-id: options-side fields win per charger, chargers
    that only exist in ``entry.data`` are restored, id-less ghost entries
    are dropped. Returns the healed list, or ``None`` when the stored list
    is already complete (no write needed). Pure function — tested in
    ``tests/test_ev_chargers_storage_heal.py``.
    """
    cleaned = [
        c for c in (opts_chargers or [])
        if isinstance(c, dict) and c.get("id")
    ]
    healed = _merge_ev_chargers_by_id(data_chargers or [], cleaned)
    if healed == list(opts_chargers or []):
        return None
    return healed


#: (#876) The Energy-Dashboard ENERGY COUNTERS, and only those.
#: ``EnergyDashboardConfig.to_dict()`` also carries power sensors and
#: ``has_*`` flags; those are live steering inputs the coordinator resolves
#: itself every cycle, and a migration that silently rewrote them would be a
#: far larger promise than the one being made here.
_ENERGY_COUNTER_KEYS = (
    "solar_energy_sensor",
    "grid_import_energy_sensor",
    "grid_export_energy_sensor",
    "battery_charge_energy_sensor",
    "battery_discharge_energy_sensor",
)


def _half_of_old_wear_cost(value: Any) -> float | None:
    """The old wear cost was per stored kWh; the setting is per half cycle.
    None = nothing usable was saved (the reader then used 0)."""
    if value in (None, ""):
        return None
    try:
        return max(0.0, float(value)) / 2
    except (TypeError, ValueError):
        return None


#: (#1528) One name per setting. Each row: the old name, the name SEM reads,
#: whether an EMPTY new value (None or "") still let the old one through, and
#: how the old value was carried over (None = as it is). This is exactly what
#: each reader did while it accepted both names, so the value a home runs on
#: does not change.
_RENAMED_OPTIONS = (
    ("battery_cycle_cost_per_kwh", "battery_cycle_cost", True,
     _half_of_old_wear_cost),
    ("enable_keba_notifications", "enable_charger_notifications", False, None),
    ("min_solar_power", "minimum_solar_power", False, None),
)


def _move_renamed_options(data: dict[str, Any], options: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any], list[Any]]:
    """(#1528) Move each saved old name to the one name SEM reads.

    The new name wins when both are saved, as it did in the readers; the old
    name is then dropped. Options shadow data, so the two are read together
    and the value is written where it will be seen."""
    data, options = dict(data), dict(options)
    moved: list[Any] = []
    for old, new, empty_counts_as_unset, carry in _RENAMED_OPTIONS:
        merged = {**data, **options}
        if old not in merged:
            continue
        unset = (merged.get(new) in (None, "") if empty_counts_as_unset
                 else new not in merged)
        if unset:
            value = merged[old] if carry is None else carry(merged[old])
            if carry is None or value is not None:
                bag = options if (old in options or new in options) else data
                bag[new] = value
                moved.append(old)
        data.pop(old, None)
        options.pop(old, None)
    return data, options, moved


def _drop_removed_options(data: dict[str, Any], options: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any], list[tuple[str, Any]]]:
    """(#1528) Take every setting that is gone out of the entry.

    Returns the two bags and what was taken, as ``(key, value)``: the value
    the home ran on (options shadow data). SEM reads none of these keys any
    more, so a stored one would only lie there. A charger's own row is
    cleaned too (the peak margin was read from it); such a key is named
    ``<charger id>: <key>``."""
    from .going_away import removed_settings
    gone = removed_settings()
    data, options = dict(data), dict(options)
    dropped: list[tuple[str, Any]] = []
    for key in gone:
        if key in options or key in data:
            dropped.append((key, options[key] if key in options else data[key]))
        data.pop(key, None)
        options.pop(key, None)
    seen: set[str] = set()
    for bag in (options, data):                 # options first: they decide
        rows = bag.get("ev_chargers")
        if not isinstance(rows, list):
            continue
        cleaned = []
        for place, row in enumerate(rows, start=1):
            if isinstance(row, dict) and any(key in row for key in gone):
                for key in gone:
                    name = f"{row.get('id') or f'charger {place}'}: {key}"
                    if key in row and name not in seen:
                        seen.add(name)
                        dropped.append((name, row[key]))
                row = {k: v for k, v in row.items() if k not in gone}
            cleaned.append(row)
        bag["ev_chargers"] = cleaned
    return data, options, dropped


async def async_migrate_entry(hass: HomeAssistant, entry: SEMConfigEntry) -> bool:
    """Migrate old config entry data to current schema.

    Migrations:
    - v1 → v2 (#98): `battery_priority_soc` semantics changed from
      legacy 3-zone "battery target before EV" (default 80) to 4-zone
      "Zone 1 floor: below this all solar → battery, EV blocked"
      (default 30). Existing entries that still carry the legacy 80%
      get remapped down to 30% so the 4-zone strategy actually leaves
      Zone 1 on a normally-charged battery.
    """
    _LOGGER.info(
        "Migrating SEM config entry from version %s.%s",
        entry.version, entry.minor_version
    )

    # Accumulators threaded across all migration steps. Each step starts
    # from these (not from ``entry.options`` / ``entry.data``) so a
    # multi-version upgrade (e.g. v3 → v5 in one call) doesn't lose the
    # earlier step's mutations. Pre-#277 each step read ``entry.options``
    # afresh; in real HA ``async_update_entry`` mutates the entry and the
    # next read picks up the change, but in tests (and in any harness
    # mocking the entry) the second step then overwrote the first. The
    # explicit accumulator makes the chain deterministic on both paths.
    accumulated_data = {**entry.data}
    accumulated_options = {**entry.options}

    if entry.version < 2:
        try:
            from .consts.core import (
                DEFAULT_BATTERY_BUFFER_SOC,
                DEFAULT_BATTERY_AUTO_START_SOC,
            )

            new_data = {**accumulated_data}
            new_options = {**accumulated_options}
            legacy_priority = max(
                cast(Any, new_options.get("battery_priority_soc")) if new_options.get("battery_priority_soc") is not None else 0,
                cast(Any, new_data.get("battery_priority_soc")) if new_data.get("battery_priority_soc") is not None else 0,
            )
            # Anything ≥ 50 is the legacy 3-zone meaning — remap.
            if legacy_priority >= 50:
                _LOGGER.warning(
                    "Migrating battery_priority_soc %s → 30 (4-zone semantics, see #98)",
                    legacy_priority,
                )
                new_data["battery_priority_soc"] = 30
                new_options.pop("battery_priority_soc", None)

            # Seed any 4-zone keys missing or null on legacy entries so the
            # number entities boot with sensible state.
            for key, default in (
                ("battery_buffer_soc", DEFAULT_BATTERY_BUFFER_SOC),
                ("battery_auto_start_soc", DEFAULT_BATTERY_AUTO_START_SOC),
            ):
                if new_data.get(key) is None:
                    new_data[key] = default

            hass.config_entries.async_update_entry(
                entry,
                data=new_data,
                options=new_options,
                version=2,
                minor_version=1,
            )
            accumulated_data, accumulated_options = new_data, new_options
        except Exception as e:
            _LOGGER.error(
                "Migration from v%s failed — keeping original config: %s",
                entry.version, e,
            )
            return False

    if entry.version < 3:
        try:
            # v2 → v3: Wrap flat ev_* keys into ev_chargers list for multi-charger support
            new_data = {**accumulated_data}
            new_options = {**accumulated_options}
            full = {**new_data, **new_options}

            # Only migrate if flat EV keys exist and ev_chargers doesn't
            if full.get("ev_charging_power_sensor") and "ev_chargers" not in full:
                _EV_FLAT_KEYS = [
                    "ev_connected_sensor", "ev_charging_sensor",
                    "ev_charging_power_sensor", "ev_charger_service",
                    "ev_charger_service_entity_id", "ev_current_control_entity",
                    "ev_current_sensor", "ev_total_energy_sensor",
                    "ev_session_energy_sensor", "ev_service_param_name",
                    "ev_charger_service_data",
                    "ev_service_device_id", "ev_start_stop_entity",
                    "ev_charge_mode_entity", "ev_charge_mode_start",
                    "ev_charge_mode_stop", "ev_start_service",
                    "ev_start_service_data", "ev_stop_service",
                    "ev_stop_service_data", "ev_charger_needs_cycle",
                    "ev_surplus_priority", "ev_load_priority",
                ]
                charger_0 = {"id": "ev_charger", "name": "EV Charger"}
                for k in _EV_FLAT_KEYS:
                    val = new_options.get(k) or new_data.get(k)
                    if val is not None:
                        charger_0[k] = val
                new_options["ev_chargers"] = [charger_0]
                _LOGGER.info(
                    "Migrated flat EV config to ev_chargers list (1 charger)"
                )

            hass.config_entries.async_update_entry(
                entry,
                data=new_data,
                options=new_options,
                version=3,
                minor_version=1,
            )
            accumulated_data, accumulated_options = new_data, new_options
        except Exception as e:
            _LOGGER.error(
                "Migration from v%s to v3 failed — keeping original config: %s",
                entry.version, e,
            )
            return False

    if entry.version < 4:
        try:
            # v3 → v4 (#255): per-charger entities are becoming the source of truth, so
            # the duplicate GLOBAL EV settings will be removed. Seed each charger's
            # per-charger value from the matching global where it's unset, so removing the
            # global later never silently resets a user's configured value. Behaviour-
            # neutral today (per-charger already falls back to the global at runtime).
            _SEED_KEYS = (
                "daily_ev_target", "daily_ev_target_max",
                "ev_target_soc", "ev_target_soc_max",
                # ``ev_night_initial_current`` is the LEGACY key name at
                # v3 time — v9→v10 (#441) renames it to ``initial_current``
                # later in the chain. Keep the legacy spelling here so a
                # v3 entry's global value is actually picked up.
                "ev_min_current", "ev_night_initial_current",
                "ev_kwh_per_100km", "ev_target_type",
                # #255 Phase 4 — also converted to per-charger
                "ev_charging_mode", "ev_phases",
                # #246 Phase 2 — per-charger charge-by deadline
                "ev_target_time",
            )
            new_data = {**accumulated_data}
            new_options = {**accumulated_options}
            full = {**new_data, **new_options}
            chargers = new_options.get("ev_chargers", new_data.get("ev_chargers"))
            if isinstance(chargers, list):
                seeded: Any
                seeded = []
                for c in chargers:
                    c = dict(c) if isinstance(c, dict) else c
                    if isinstance(c, dict):
                        for key in _SEED_KEYS:
                            gval = full.get(key)
                            # ev_target_type carries a legacy alias (ev_target_mode, #235)
                            if key == "ev_target_type" and gval is None:
                                gval = full.get("ev_target_mode")
                            if c.get(key) is None and gval is not None:
                                c[key] = gval
                    seeded.append(c)
                new_options["ev_chargers"] = seeded
            hass.config_entries.async_update_entry(
                entry, data=new_data, options=new_options,
                version=4, minor_version=1,
            )
            accumulated_data, accumulated_options = new_data, new_options
        except Exception as e:
            _LOGGER.error(
                "Migration from v%s to v4 failed — keeping original config: %s",
                entry.version, e,
            )
            return False

    if entry.version < 5:
        try:
            # v4 → v5 (#277 Phase A): seed per-charger ``charge_mode`` from
            # the existing toggle state. The new selector is the consolidated
            # user-intent layer that will replace the four-toggle UX in
            # Phase B; here we just derive the equivalent named mode so the
            # selector reflects the user's actual current behaviour on first
            # boot post-upgrade. Legacy toggles are kept unchanged — they
            # remain authoritative for the strategy machine until Phase B
            # makes ``charge_mode`` the source of truth.
            new_data = {**accumulated_data}
            new_options = {**accumulated_options}
            full = {**new_data, **new_options}
            chargers = new_options.get("ev_chargers", new_data.get("ev_chargers"))
            if isinstance(chargers, list):
                seeded = []
                for c in chargers:
                    c = dict(c) if isinstance(c, dict) else c
                    if isinstance(c, dict) and c.get("charge_mode") is None:
                        c["charge_mode"] = _derive_charge_mode(
                            c, full, hass,
                        )
                        _LOGGER.info(
                            "Charger %s: derived charge_mode=%s from legacy toggles",
                            c.get("id", "ev_charger"), c["charge_mode"],
                        )
                    seeded.append(c)
                new_options["ev_chargers"] = seeded

            hass.config_entries.async_update_entry(
                entry, data=new_data, options=new_options,
                version=5, minor_version=1,
            )
            accumulated_data, accumulated_options = new_data, new_options
        except Exception as e:
            _LOGGER.error(
                "Migration from v%s to v5 failed — keeping original config: %s",
                entry.version, e,
            )
            return False

    if entry.version < 6:
        try:
            # v5 → v6 (#277 Phase B fix-up): narrow re-derivation for the
            # pv/auto + tariff_on combinations that Phase A's derivation
            # silently dropped (was: ``if mode == "auto" and tariff``,
            # which missed the legacy ``mode=pv`` group).  Phase B fixed
            # the derivation in both ``_derive_charge_mode`` and
            # ``effective_charge_mode_for`` to also map
            # ``pv/self_consumption + tariff_on`` → ``solar_plus_cheap``;
            # this step propagates that fix to chargers that already
            # ran through Phase A's v4→v5 with the buggy derivation.
            #
            # Condition is unambiguous: stored mode is the catch-all
            # ``min_plus_solar``, legacy mode is one of the pv-family,
            # and the per-charger tariff switch is currently ON. That
            # combination can only be produced by Phase A's missing
            # tariff branch — a user who explicitly picked
            # ``min_plus_solar`` from the new selector AFTER Phase A
            # would also satisfy the condition, but their UI experience
            # is improved by the fix: the selector label finally matches
            # the tariff intent they expressed.
            new_data = {**accumulated_data}
            new_options = {**accumulated_options}
            full = {**new_data, **new_options}
            chargers = new_options.get("ev_chargers", new_data.get("ev_chargers"))
            if isinstance(chargers, list):
                fixed = []
                for c in chargers:
                    c = dict(c) if isinstance(c, dict) else c
                    if (
                        isinstance(c, dict)
                        and c.get("charge_mode") == "min_plus_solar"
                    ):
                        legacy_mode = (
                            c.get("ev_charging_mode")
                            or full.get("ev_charging_mode")
                            or "pv"
                        )
                        cid = c.get("id", "ev_charger")
                        tariff_on = hass.states.is_state(
                            f"switch.sem_charger_{cid}_tariff_optimized", "on",
                        )
                        if (
                            tariff_on
                            and legacy_mode in ("pv", "auto", "self_consumption")
                        ):
                            c["charge_mode"] = "solar_plus_cheap"
                            _LOGGER.info(
                                "Charger %s: corrected charge_mode "
                                "min_plus_solar → solar_plus_cheap "
                                "(tariff intent preserved)",
                                cid,
                            )
                    fixed.append(c)
                new_options["ev_chargers"] = fixed
            hass.config_entries.async_update_entry(
                entry, data=new_data, options=new_options,
                version=6, minor_version=1,
            )
            accumulated_data, accumulated_options = new_data, new_options
        except Exception as e:
            _LOGGER.error(
                "Migration from v%s to v6 failed — keeping original config: %s",
                entry.version, e,
            )
            return False

    if entry.version < 7:
        try:
            # v6 → v7 (#277 Phase C): drop the now-dead legacy
            # ``ev_charging_mode`` per-charger key. Phase C made the
            # named ``charge_mode`` the authoritative input to both
            # the strategy machine and ``_tariff_optimized_for``; the
            # legacy mode string is no longer read anywhere. Removing
            # it from the persisted config prevents stale values from
            # leaking back into the UI (the ``select.sem_charger_<id>
            # _ev_charging_mode`` entity is also retired in Phase C —
            # the entity registry's stale-cleanup in ``select.py``
            # purges the orphans).
            #
            # The corresponding legacy switches were removed from
            # ``switch.py`` in Phase C; the registry's stale-cleanup
            # in that file removes the per-charger night/smart/tariff
            # switch entries the same way.
            new_data = {**accumulated_data}
            new_options = {**accumulated_options}
            chargers = new_options.get("ev_chargers", new_data.get("ev_chargers"))
            if isinstance(chargers, list):
                cleaned: Any
                cleaned = []
                for c in chargers:
                    c = dict(c) if isinstance(c, dict) else c
                    if isinstance(c, dict) and "ev_charging_mode" in c:
                        removed_value = c.pop("ev_charging_mode")
                        _LOGGER.info(
                            "Charger %s: dropped dead config key "
                            "ev_charging_mode=%s (Phase C — charge_mode "
                            "is authoritative)",
                            c.get("id", "ev_charger"), removed_value,
                        )
                    cleaned.append(c)
                new_options["ev_chargers"] = cleaned
            # Top-level ``ev_charging_mode`` (legacy global default) is
            # also gone now — nothing reads it. Same removal logic; the
            # top level only had it via #255 seeding, never the source
            # of truth post-v4.
            if "ev_charging_mode" in new_options:
                new_options.pop("ev_charging_mode")
            hass.config_entries.async_update_entry(
                entry, data=new_data, options=new_options,
                version=7, minor_version=1,
            )
            accumulated_data, accumulated_options = new_data, new_options
        except Exception as e:
            _LOGGER.error(
                "Migration from v%s to v7 failed — keeping original config: %s",
                entry.version, e,
            )
            return False

    if entry.version < 8:
        try:
            # v7 → v8 (#359): flip stored ``tariff_classification_mode``
            # from "static" to "percentile" when ``tariff_mode == "dynamic"``.
            # Background: percentile became the install default in beta.12
            # (#373) because the static 0.15/0.35 CHF cutoffs misclassify
            # dynamic-tariff prices across every non-Swiss market. Entries
            # created before that still carry "static" in storage even after
            # the install default changed, and the static branch in
            # ``tariff_provider._classify_price`` keeps firing — visible
            # symptom (#359): RienduPre's ``classifier_path`` attribute
            # reading ``static_fixed_cutoffs`` while the live price is well
            # outside any reasonable static band. Idempotent: a user who
            # explicitly wants static classification on a calendar/static
            # tariff is untouched (gated on dynamic mode).
            new_data = {**accumulated_data}
            new_options = {**accumulated_options}
            full = {**new_data, **new_options}
            if full.get("tariff_mode") == "dynamic":
                flipped = False
                if new_options.get("tariff_classification_mode") == "static":
                    new_options["tariff_classification_mode"] = "percentile"
                    flipped = True
                if new_data.get("tariff_classification_mode") == "static":
                    new_data["tariff_classification_mode"] = "percentile"
                    flipped = True
                if flipped:
                    _LOGGER.info(
                        "Migrated tariff_classification_mode static→percentile "
                        "for dynamic tariff (#359)"
                    )
            hass.config_entries.async_update_entry(
                entry, data=new_data, options=new_options,
                version=8, minor_version=1,
            )
            accumulated_data, accumulated_options = new_data, new_options
        except Exception as e:
            _LOGGER.error(
                "Migration from v%s to v8 failed — keeping original config: %s",
                entry.version, e,
            )
            return False

    if entry.version < 9:
        try:
            # v8 → v9 (#440 ADR 0010 #3): every ``ev_chargers`` entry
            # gets a ``vehicle_min_current`` field defaulting to ``None``
            # (= "use the loadpoint ``ev_min_current``"). Optional per-car
            # override letting users record handshake-floor minimums
            # (e.g. Renault Zoe ~9 A) without raising the SEM-side floor
            # other chargers in the fleet may want at 6 A. Forward-compat:
            # existing entries that already have the key are left alone.
            new_data = {**accumulated_data}
            new_options = {**accumulated_options}
            for bag in (new_data, new_options):
                chargers = bag.get("ev_chargers")
                if isinstance(chargers, list):
                    for c in chargers:
                        if isinstance(c, dict) and "vehicle_min_current" not in c:
                            c["vehicle_min_current"] = None
            hass.config_entries.async_update_entry(
                entry, data=new_data, options=new_options,
                version=9, minor_version=1,
            )
            accumulated_data, accumulated_options = new_data, new_options
        except Exception as e:
            _LOGGER.error(
                "Migration from v%s to v9 failed — keeping original config: %s",
                entry.version, e,
            )
            return False

    if entry.version < 10:
        try:
            # v9 → v10 (#441): rename ``ev_night_initial_current`` to
            # ``initial_current`` at both the top level (legacy global
            # key) and on each ``ev_chargers`` entry. The "night" prefix
            # was misleading — the value is the session-start ramp
            # current, applied whenever a session begins, not strictly
            # at nighttime. Display label moves from "Start Amps" to
            # "Vehicle Start Amps" to group with the new per-vehicle
            # Min Amps. The old ``number.sem_charger_<id>_night_initial_current``
            # entity is auto-removed by ``number.py:_cleanup_stale_entities``
            # on next setup (the description key is renamed so the old
            # key is no longer in the valid_keys set).
            new_data = {**accumulated_data}
            new_options = {**accumulated_options}
            for bag in (new_data, new_options):
                if "ev_night_initial_current" in bag and "initial_current" not in bag:
                    bag["initial_current"] = bag.pop("ev_night_initial_current")
                elif "ev_night_initial_current" in bag:
                    bag.pop("ev_night_initial_current")  # both present — drop stale
                chargers = bag.get("ev_chargers")
                if isinstance(chargers, list):
                    for c in chargers:
                        if not isinstance(c, dict):
                            continue
                        if "ev_night_initial_current" in c and "initial_current" not in c:
                            c["initial_current"] = c.pop("ev_night_initial_current")
                        elif "ev_night_initial_current" in c:
                            c.pop("ev_night_initial_current")
            hass.config_entries.async_update_entry(
                entry, data=new_data, options=new_options,
                version=10, minor_version=1,
            )
            accumulated_data, accumulated_options = new_data, new_options
        except Exception as e:
            _LOGGER.error(
                "Migration from v%s to v10 failed — keeping original config: %s",
                entry.version, e,
            )
            return False

    if entry.version < 11:
        # v10 → v11 (#446): pre-#446 the Configuration tab allowed users to
        # save ``ev_target_type="soc"`` without configuring a
        # ``vehicle_soc_entity``. The runtime then silently fell back to
        # the taper detector's ``estimated_soc`` to compute the kWh
        # budget — causing the PROD 2026-06-06 IDLE-stuck-at-120 W bug.
        # Going forward the GUI prevents the bad combination; here we
        # clean up the existing data so the runtime sees only valid
        # ``(ev_target_type, vehicle_soc_entity)`` pairs.
        try:
            new_data = {**accumulated_data}
            new_options = {**accumulated_options}
            cleaned = 0

            def _scrub(bag: dict[str, Any]) -> int:
                """Clean up a data/options bag in place. Returns scrubs."""
                scrubs = 0
                # Per-charger entries
                chargers = bag.get("ev_chargers")
                if isinstance(chargers, list):
                    for c in chargers:
                        if not isinstance(c, dict):
                            continue
                        if c.get("ev_target_type") == "soc" and not c.get("vehicle_soc_entity"):
                            c["ev_target_type"] = "kwh"
                            scrubs += 1
                # Integration-level legacy default (single-charger installs)
                if (
                    bag.get("ev_target_type") == "soc"
                    and not any(
                        c.get("vehicle_soc_entity")
                        for c in (bag.get("ev_chargers") or [])
                        if isinstance(c, dict)
                    )
                ):
                    bag["ev_target_type"] = "kwh"
                    scrubs += 1
                # Legacy field name ``ev_target_mode`` — same treatment
                if (
                    bag.get("ev_target_mode") == "soc"
                    and not any(
                        c.get("vehicle_soc_entity")
                        for c in (bag.get("ev_chargers") or [])
                        if isinstance(c, dict)
                    )
                ):
                    bag["ev_target_mode"] = "kwh"
                    scrubs += 1
                return scrubs

            cleaned += _scrub(new_data)
            cleaned += _scrub(new_options)

            hass.config_entries.async_update_entry(
                entry, data=new_data, options=new_options,
                version=11, minor_version=1,
            )
            accumulated_data, accumulated_options = new_data, new_options
            if cleaned:
                _LOGGER.info(
                    "#446 cleanup: %d ev_target_type field(s) reset from 'soc' "
                    "to 'kwh' (no vehicle_soc_entity configured)", cleaned,
                )
        except Exception as e:
            _LOGGER.error(
                "Migration from v%s to v11 failed — keeping original config: %s",
                entry.version, e,
            )
            return False

    if entry.version < 12:
        # v11 → v12 (#135): drop the stale top-level ``ev_session_energy_sensor``
        # left over from the v2 → v3 multi-charger migration. The per-charger
        # ``ev_chargers[].ev_session_energy_sensor`` has been the canonical
        # source since v3; the top-level copy was kept for back-compat but
        # is never read by any decision path. PROD 2026-06-07 surfaced a
        # case where it pointed at the wrong sensor (``keba_p30_energy_target``
        # — the user setpoint, always 0) and confused diagnostics. Drop it.
        try:
            new_data = {**accumulated_data}
            new_options = {**accumulated_options}
            # Combine chargers from BOTH bags — the chargers list lives in
            # one or the other depending on install age, and the stale
            # top-level key can live in either too. We need the union when
            # deciding whether to drop.
            chargers_union: list[Any] = []
            for bag in (new_data, new_options):
                bag_chargers = bag.get("ev_chargers")
                if isinstance(bag_chargers, list):
                    chargers_union.extend(c for c in bag_chargers if isinstance(c, dict))
            any_per_charger = any(
                c.get("ev_session_energy_sensor") for c in chargers_union
            )
            cleaned = 0
            if any_per_charger:
                for bag in (new_data, new_options):
                    if "ev_session_energy_sensor" in bag:
                        bag.pop("ev_session_energy_sensor", None)
                        cleaned += 1
            hass.config_entries.async_update_entry(
                entry, data=new_data, options=new_options,
                version=12, minor_version=1,
            )
            accumulated_data, accumulated_options = new_data, new_options
            if cleaned:
                _LOGGER.info(
                    "#135 cleanup: dropped stale top-level "
                    "ev_session_energy_sensor from %d bag(s); per-charger "
                    "value remains canonical", cleaned,
                )
        except Exception as e:
            _LOGGER.error(
                "Migration from v%s to v12 failed — keeping original config: %s",
                entry.version, e,
            )
            return False

    if entry.version < 13:
        # v12 → v13 (#470): split the conflated ``ev_surplus_priority`` into
        # a surplus-allocation order and a load-shed order. Seed each
        # charger's ``ev_shed_priority`` from its current
        # ``ev_surplus_priority`` (legacy alias ``ev_load_priority``) so the
        # decoupling is behaviour-neutral until the user deliberately
        # diverges them. Writing the value explicitly (rather than relying
        # on the runtime fallback) means a later flip of one field is an
        # obvious, isolated change in the config.
        try:
            new_data = {**accumulated_data}
            new_options = {**accumulated_options}
            full = {**new_data, **new_options}
            seeded = 0
            for bag in (new_data, new_options):
                chargers = bag.get("ev_chargers")
                if not isinstance(chargers, list):
                    continue
                rebuilt = []
                for c in chargers:
                    if isinstance(c, dict) and c.get("ev_shed_priority") is None:
                        c = dict(c)
                        src = c.get("ev_surplus_priority")
                        if src is None:
                            src = c.get("ev_load_priority")
                        if src is None:
                            src = full.get("ev_surplus_priority")
                        if src is not None:
                            c["ev_shed_priority"] = int(src)
                            seeded += 1
                    rebuilt.append(c)
                bag["ev_chargers"] = rebuilt
            hass.config_entries.async_update_entry(
                entry, data=new_data, options=new_options,
                version=13, minor_version=1,
            )
            accumulated_data, accumulated_options = new_data, new_options
            if seeded:
                _LOGGER.info(
                    "#470: seeded ev_shed_priority from ev_surplus_priority "
                    "for %d charger(s)", seeded,
                )
        except Exception as e:
            _LOGGER.error(
                "Migration from v%s to v13 failed — keeping original config: %s",
                entry.version, e,
            )
            return False

    if entry.version < 14:
        # v13 → v14 (#533): deactivate battery→grid arbitrage for the stable
        # release. A restart that stranded an in-flight Huawei forcible
        # discharge drained a real battery to its reserve floor (#532), so the
        # selling path is being held back until it has soaked. Force the global
        # toggle OFF on upgrade; the dashboard arbitrage section is hidden too,
        # so it can't be re-enabled from the UI. The decision code + per-battery
        # modes stay intact — arbitrage returns in a later release (#533).
        try:
            new_data = {**accumulated_data}
            new_options = {**accumulated_options}
            was_on = bool(
                new_options.get("battery_grid_arbitrage_enabled")
                or new_data.get("battery_grid_arbitrage_enabled")
            )
            new_data["battery_grid_arbitrage_enabled"] = False
            new_options["battery_grid_arbitrage_enabled"] = False
            hass.config_entries.async_update_entry(
                entry, data=new_data, options=new_options,
                version=14, minor_version=1,
            )
            accumulated_data, accumulated_options = new_data, new_options
            if was_on:
                _LOGGER.warning(
                    "#533: battery→grid arbitrage was enabled — forced OFF for "
                    "the stable release (re-enabled in a later version after "
                    "review/soak).",
                )
        except Exception as e:
            _LOGGER.error(
                "Migration from v%s to v14 failed — keeping original config: %s",
                entry.version, e,
            )
            return False

    if entry.version < 15:
        # v14 → v15 (#576): the per-charger ``ev_shed_priority`` knob is
        # retired. Surplus order AND shed order are now the single drag-list
        # position (shed = the reverse walk — latest-to-charge sheds first),
        # so the separate field is dead. Strip it from every stored charger so
        # upgraded installs don't carry an ignored value. ``ev_surplus_priority``
        # is kept — it seeds the drag order at boot.
        try:
            new_data = {**accumulated_data}
            new_options = {**accumulated_options}
            stripped = 0
            for bag in (new_data, new_options):
                chargers = bag.get("ev_chargers")
                if not isinstance(chargers, list):
                    continue
                rebuilt = []
                for c in chargers:
                    if isinstance(c, dict) and "ev_shed_priority" in c:
                        c = {k: v for k, v in c.items() if k != "ev_shed_priority"}
                        stripped += 1
                    rebuilt.append(c)
                bag["ev_chargers"] = rebuilt
            hass.config_entries.async_update_entry(
                entry, data=new_data, options=new_options,
                version=15, minor_version=1,
            )
            accumulated_data, accumulated_options = new_data, new_options
            if stripped:
                _LOGGER.info(
                    "#576: removed the retired ev_shed_priority from %d "
                    "charger(s) — shed order now follows the drag list", stripped,
                )
        except Exception as e:
            _LOGGER.error(
                "Migration from v%s to v15 failed — keeping original config: %s",
                entry.version, e,
            )
            return False

    if entry.version < 16:
        # v15 → v16 (#604): retire the remaining legacy EV priority flags.
        # ``ev_load_priority`` was a pre-#470 alias for the surplus priority —
        # map it into ``ev_surplus_priority`` where that is absent, then drop
        # it. ``ev_shed_priority`` (already stripped from chargers in v15) and
        # ``ev_priority_over_battery`` (fed a planner knob that was never
        # reachable from any UI, so it always held its default) are deleted
        # wherever they linger — top level AND per-charger entries. The ONE
        # drag list (#576) is the single priority axis; shed order stays the
        # reverse walk (#470 rule preserved by list position).
        _LEGACY_PRIO_KEYS = (
            "ev_load_priority", "ev_shed_priority", "ev_priority_over_battery",
        )
        try:
            new_data = {**accumulated_data}
            new_options = {**accumulated_options}
            mapped = removed = 0
            # Captured BEFORE any alias mapping: only an ORIGINAL global
            # canonical outranked the per-charger alias in the old fallback
            # chain (charger-surplus → global-surplus → charger-alias →
            # global-alias). A mapped global ALIAS ranked BELOW the
            # charger alias, so it must not block the per-charger mapping.
            _orig_global_surplus = (
                new_data.get("ev_surplus_priority")
                if new_data.get("ev_surplus_priority") is not None
                else new_options.get("ev_surplus_priority")
            )
            for bag in (new_data, new_options):
                # top-level: map alias → canonical, then delete legacy keys
                if new_data.get("ev_surplus_priority") is None \
                        and new_options.get("ev_surplus_priority") is None \
                        and bag.get("ev_load_priority") is not None:
                    try:
                        bag["ev_surplus_priority"] = int(bag["ev_load_priority"])
                        mapped += 1
                    except (TypeError, ValueError):
                        pass
                for k in _LEGACY_PRIO_KEYS:
                    if k in bag:
                        del bag[k]
                        removed += 1
                chargers = bag.get("ev_chargers")
                if not isinstance(chargers, list):
                    continue
                rebuilt = []
                for c in chargers:
                    if isinstance(c, dict):
                        c = dict(c)
                        if _orig_global_surplus is None \
                                and c.get("ev_surplus_priority") is None \
                                and c.get("ev_load_priority") is not None:
                            try:
                                c["ev_surplus_priority"] = int(c["ev_load_priority"])
                                mapped += 1
                            except (TypeError, ValueError):
                                pass
                        for k in _LEGACY_PRIO_KEYS:
                            if k in c:
                                del c[k]
                                removed += 1
                    rebuilt.append(c)
                bag["ev_chargers"] = rebuilt
            hass.config_entries.async_update_entry(
                entry, data=new_data, options=new_options,
                version=16, minor_version=1,
            )
            accumulated_data, accumulated_options = new_data, new_options
            if mapped or removed:
                _LOGGER.info(
                    "#604: retired legacy EV priority flags — mapped %d "
                    "ev_load_priority value(s) to ev_surplus_priority, "
                    "removed %d legacy key(s)", mapped, removed,
                )
        except Exception as e:
            _LOGGER.error(
                "Migration from v%s to v16 failed — keeping original config: %s",
                entry.version, e,
            )
            return False

    if entry.version < 17:
        # (#758) v1.8 turns the energy plan into an ACTUATOR: its blocks
        # drive the EV charger, the battery and the cheap-hours loads. The
        # kill switch is ``switch.sem_energy_plan_actuation``, and it defaults
        # to on — correct for a fresh install, where the user chose the
        # feature, and wrong for an UPGRADE, where nobody chose anything.
        # RestoreEntity cannot help: the switch is new, so there is no prior
        # state to restore and every upgrading install lands on the default.
        #
        # So the migration writes the value down. Not to change it — the
        # answer is the same True — but to turn an implied default into a
        # recorded decision, and to say so once, in the one place a user
        # reliably reads. An explicit False is never touched: someone who
        # already turned it off has decided, and a migration that overrides
        # a decision is worse than one that never ran.
        try:
            new_options = {**accumulated_options}
            announce = "energy_plan_actuation" not in new_options
            if announce:
                new_options["energy_plan_actuation"] = True
            hass.config_entries.async_update_entry(
                entry, data={**accumulated_data}, options=new_options,
                version=17, minor_version=1,
            )
            accumulated_options = new_options
        except Exception as e:
            _LOGGER.error(
                "Migration from v%s to v17 failed — keeping original "
                "config: %s", entry.version, e,
            )
            return False
        if announce:
            # Deliberately OUTSIDE the migration's try: the option is
            # already written and the entry already bumped. An
            # announcement that cannot be delivered (no notification
            # service in a minimal hass, a busy bus) is a missed message,
            # not a failed migration — failing here would roll a user
            # back over a notification.
            try:
                await hass.services.async_call(
                    "persistent_notification", "create",
                    {
                        "title": "SEM now plans your night",
                        "message": (
                            "This version lets the energy plan drive the "
                            "hardware: your EV charger, battery and "
                            "cheap-hours devices now run in the windows the "
                            "plan picks, instead of only being advised.\n\n"
                            "It is **on**. To go back to the purely reactive "
                            "behaviour, turn off "
                            "`switch.sem_energy_plan_actuation` — the plan "
                            "stays visible on the Energy Plan card either "
                            "way.\n\n"
                            "[How to read tonight's plan]"
                            "(https://github.com/traktore-org/sem-community/"
                            "blob/develop/docs/ENERGY_PLANNER.md)"
                        ),
                        "notification_id": "sem_energy_plan_actuation_v18",
                    },
                    blocking=False,
                )
            except Exception as e:  # noqa: BLE001
                _LOGGER.warning(
                    "#758: energy-plan actuation notice not delivered (%s) — "
                    "the option is written; the switch is "
                    "switch.sem_energy_plan_actuation", e,
                )

    if entry.version < 18:
        # (#638) The planner was named for the night it started with, and it
        # outgrew the name — it plans the day too. Renaming the code is free.
        # Renaming a RECORDED DECISION is not: v17 wrote the actuation answer
        # under ``overnight_actuation``, and a user who turned actuation off
        # recorded their "no" there. Read only the new name and that "no"
        # becomes silence — and silence means the default, which is ON. The
        # rename would hand their hardware back to the planner.
        #
        # So carry the answer across, in both places ``_configured`` looks,
        # and retire the old key: two names for one decision is the next bug.
        try:
            new_data = {**accumulated_data}
            new_options = {**accumulated_options}
            carried = False
            for bag in (new_data, new_options):
                if "overnight_actuation" in bag:
                    bag["energy_plan_actuation"] = bag.pop("overnight_actuation")
                    carried = True
            hass.config_entries.async_update_entry(
                entry, data=new_data, options=new_options,
                version=18, minor_version=1,
            )
            accumulated_data, accumulated_options = new_data, new_options
            if carried:
                _LOGGER.info(
                    "#638: carried the actuation choice across the rename — "
                    "overnight_actuation is now energy_plan_actuation "
                    "(switch.sem_energy_plan_actuation)"
                )
        except Exception as e:
            _LOGGER.error(
                "Migration from v%s to v18 failed — keeping original "
                "config: %s", entry.version, e,
            )
            return False

    if entry.version == 18 and entry.minor_version < 2:
        # (#876) The Energy-Dashboard COUNTER keys are written by the config
        # flow when an entry is CREATED and by nothing else, so an entry that
        # predates that merge never acquires them — and no migration between
        # v1 and v18 added them.
        #
        # It hides in plain sight because the coordinator re-reads the Energy
        # Dashboard every cycle, so live operation is unaffected. Only code
        # that reads the ENTRY breaks, and there is one that matters:
        # ``night_backfill.py`` looks up ``battery_discharge_energy_sensor``
        # and, not finding it, answers "no battery discharge energy sensor
        # configured" and writes nothing. The service that exists to spare a
        # new install the five-night wait was dead on precisely the OLDEST
        # installs — the ones whose history was worth recovering. Measured:
        # PROD's entry (created 2025-11-10, never re-installed) carried 35
        # data keys against the branch rig's 40 on identical hardware, the
        # difference being exactly these five, with every counter present and
        # years deep in the recorder.
        #
        # Additive only. A key already set — in data OR in options, because
        # options shadow data and the coordinator reads the merged view — is
        # the user's own answer and is left alone.
        try:
            merged = {**accumulated_data, **accumulated_options}
            missing = [k for k in _ENERGY_COUNTER_KEYS if not merged.get(k)]
            new_data = {**accumulated_data}
            filled: dict[str, Any] = {}
            if missing:
                from .ha_energy_reader import read_energy_dashboard_config
                ed = await read_energy_dashboard_config(hass, quiet=True)
                if ed is not None:
                    found = ed.to_dict()
                    filled = {k: found[k] for k in missing if found.get(k)}
                    new_data.update(filled)
            hass.config_entries.async_update_entry(
                entry, data=new_data, options=accumulated_options,
                version=18, minor_version=2,
            )
            accumulated_data = new_data
            if filled:
                _LOGGER.info(
                    "#876: filled %d Energy-Dashboard counter(s) this entry "
                    "never received (%s) — battery-night backfill can now "
                    "read this install's own history",
                    len(filled), ", ".join(sorted(filled)),
                )
        except Exception as e:  # noqa: BLE001
            # Deliberately NOT a failed migration, and deliberately NOT
            # bumped: the Energy Dashboard may simply not be readable this
            # early. Leaving the entry at 18.1 means HA calls us again next
            # restart, which is the retry. Setup proceeds either way — an
            # install must never fail to load over a key it has lived
            # without for months.
            _LOGGER.warning(
                "#876: could not read the Energy Dashboard to fill the "
                "counter keys (will retry on next restart): %s", e,
            )

    if entry.version == 18 and entry.minor_version < 3:
        # (#1528) Three settings were read under two names each. The old
        # names are moved to the one name SEM reads, with the value the
        # reader used, so no home runs on a different number afterwards.
        #
        # A MINOR step, so a home can go back: Home Assistant refuses an
        # entry whose major version is newer than the code, and loads one
        # whose minor is. The older readers took the new name first, so
        # they find every moved value.
        #
        # An entry still at 18.1 (its counter keys could not be read above)
        # keeps that number: the names are moved now, and the next start
        # asks for the counters again and then lands on 18.3. The move
        # changes nothing the second time.
        try:
            new_data, new_options, moved = _move_renamed_options(
                accumulated_data, accumulated_options)
            counters_done = entry.minor_version >= 2
            if moved or counters_done:
                hass.config_entries.async_update_entry(
                    entry, data=new_data, options=new_options,
                    **cast("dict[str, Any]", {"version": 18, "minor_version": 3}
                       if counters_done else {}),
                )
            accumulated_data, accumulated_options = new_data, new_options
            if moved:
                _LOGGER.info(
                    "#1528: moved %d setting(s) saved under an old name to "
                    "the name SEM reads (%s)", len(moved), ", ".join(moved))
        except Exception as e:
            _LOGGER.error(
                "Migration from v%s.%s to v18.3 failed — keeping original "
                "config: %s", entry.version, entry.minor_version, e,
            )
            return False

    if entry.version == 18 and entry.minor_version < 4:
        # (#1528) 16 settings no screen showed are gone: SEM uses its own
        # value for each. A home that had changed one was told one release
        # before, by a Repair with both values. A stored one is taken out
        # here, and the log names it with the value the home ran on.
        #
        # A MINOR step, like 18.3: a home can go back to the release
        # before. It then runs on SEM's own values there too.
        #
        # An entry that could not reach 18.3 above keeps its number: the
        # keys are taken out now and the next start lands on 18.4. Taking
        # them out changes nothing the second time.
        try:
            new_data, new_options, dropped = _drop_removed_options(
                accumulated_data, accumulated_options)
            names_done = entry.minor_version >= 3
            if dropped or names_done:
                hass.config_entries.async_update_entry(
                    entry, data=new_data, options=new_options,
                    **cast("dict[str, Any]", {"version": 18, "minor_version": 4}
                       if names_done else {}),
                )
            accumulated_data, accumulated_options = new_data, new_options
            for key, value in dropped:
                _LOGGER.warning(
                    "#1528: the setting %s is gone. This home had %r; SEM "
                    "now uses its own value", key, value)
        except Exception as e:
            _LOGGER.error(
                "Migration from v%s.%s to v18.4 failed — keeping original "
                "config: %s", entry.version, entry.minor_version, e,
            )
            return False

    _LOGGER.info("Migration to version %s.%s done", entry.version, entry.minor_version)
    return True


from .utils.device_names import (  # noqa: E402  (#1053)
    HEAT_PUMP_DEFAULT, charger_display_name, device_display_name,
)


def _note_unit_ids(coordinator: Any, chargers: list[Any], heat_pump_rows: list[dict[str, Any]]) -> None:
    """(#1421) Note the charger and heat pump ids of this setup in SEM's
    store (``SEMStorage.note_unit_ids``). The charger ids are the ones
    setup built (``_ev_devices``, the flat-key charger too) and the saved
    list's."""
    from .unit_ids import CHARGERS, HEAT_PUMPS

    storage = getattr(coordinator, "_storage", None)
    if storage is None:
        return
    try:
        charger_ids = set(getattr(coordinator, "_ev_devices", None) or {})
        charger_ids |= {str(c.get("id")) for c in chargers or []
                        if isinstance(c, dict) and c.get("id")}
        storage.note_unit_ids(CHARGERS, charger_ids)
        storage.note_unit_ids(HEAT_PUMPS, {
            str(r.get("id")) for r in heat_pump_rows or []
            if isinstance(r, dict) and str(r.get("id") or "").startswith("heat_pump_")})
    except Exception:  # noqa: BLE001 — a note never costs a setup
        _LOGGER.debug("unit id note failed", exc_info=True)


def _sweep_orphan_charger_repairs(hass: HomeAssistant, coordinator: Any, chargers: list[Any],
                                  keep_ids: tuple[Any, ...] = ()) -> int:
    """(#1139) Clear the per-charger Repairs no registered charger owns.

    The pairs are the ones ``SEMCoordinator._check_charger_control_entities``
    judges: each listed charger's own control entities. A charger id is kept
    when it is listed (a parked or skipped one may come back without a
    reload), was registered (a positional or flat-key fallback), or is in
    ``keep_ids`` (the late-found primary, which appears after setup).
    """
    from .coordinator.repair_issues import clear_orphan_charger_repairs
    keys = [k for k, _ in getattr(coordinator, "_CONTROL_CAPABILITIES", ())]
    if not keys:
        return 0      # no control check to judge by: delete nothing
    rows = [c for c in (chargers or []) if isinstance(c, dict)]
    ids = {str(c["id"]) for c in rows if c.get("id")}
    ids |= {str(cid) for cid in (getattr(coordinator, "_ev_devices", None) or {})}
    ids |= {str(cid) for cid in keep_ids}
    pairs = {(str(c["id"]), str(c[k])) for c in rows if c.get("id")
             for k in keys if c.get(k)}
    return clear_orphan_charger_repairs(
        hass, charger_ids=ids, control_entities=pairs)


def _heat_pump_rows(
    full_config: dict[str, Any], *, warn: bool = True,
) -> list[dict[str, Any]]:
    """#685: one row per heat pump — flat keys are the PRIMARY unit
    (device_id "heat_pump", full back-compat), the ``heat_pumps`` list
    holds additional units with the same key names. ``warn=False`` for a
    caller that only reads the ids: setup already logged a renamed one."""
    rows: list[dict[str, Any]] = [{
        "id": "heat_pump",
        "name": full_config.get("heat_pump_name", HEAT_PUMP_DEFAULT),
        **{k: full_config.get(k) for k in (
            "heat_pump_relay1_entity", "heat_pump_relay2_entity",
            "heat_pump_climate_entity", "heat_pump_power_sensor",
            "heat_pump_energy_sensor", "heat_pump_temperature_sensor",
            "heat_pump_heat_energy_sensor",   # (#1081)
            "heat_pump_rated_power", "heat_pump_priority",
            "heat_pump_boost_offset", "heat_pump_max_setpoint",
            "heat_pump_force_on_threshold", "heat_pump_cop",
            "heat_pump_invert_sg_ready",
            "heat_pump_step_down",   # (#1323)
            "heat_pump_sg_ready_service", "heat_pump_sg_ready_service_data",
            "heat_pump_sg_ready_state_entity",
            "heat_pump_relay1_on_value", "heat_pump_relay1_off_value",
            "heat_pump_relay2_on_value", "heat_pump_relay2_off_value",
            # (#812) the pump's own tariff and meter
            "heat_pump_tariff_rate", "heat_pump_tariff_entity",
            "heat_pump_tariff_meter",
        ) if full_config.get(k) not in (None, "")},
    }]
    # (#990) Two rows may carry the SAME id — a config written by a build
    # that minted ids from the list position survives a removal that
    # renumbers it. ``register_device`` keys on device_id, so a collision
    # does not fail: the second unit quietly replaces the first and one
    # physical pump is never driven again, while the log still counts two.
    # A duplicate is therefore renamed onto the first free number here —
    # losing a device is the one outcome that must not be silent.
    _seen = {"heat_pump"}
    for _i, _row in enumerate(full_config.get("heat_pumps") or []):
        if not isinstance(_row, dict):
            continue
        _id = str(_row.get("id") or f"heat_pump_{_i + 2}")
        if _id in _seen:
            _n = _i + 2
            while f"heat_pump_{_n}" in _seen:
                _n += 1
            if warn:
                _LOGGER.warning(
                    "Heat pump #%d reuses device id '%s' — registering it as "
                    "'heat_pump_%d' so it is not dropped (#990)",
                    _i + 2, _id, _n,
                )
            _id = f"heat_pump_{_n}"
        _seen.add(_id)
        rows.append({**_row, "id": _id,
                     "name": _row.get("name") or f"{HEAT_PUMP_DEFAULT} {_i + 2}"})
    return rows


def _heat_pump_row_controllable(row: dict[str, Any]) -> bool:
    """A row is registrable when it has a control path: both SG-Ready
    relays, a climate entity, or a service call (#801)."""
    r1 = row.get("heat_pump_relay1_entity")
    r2 = row.get("heat_pump_relay2_entity")
    cl = row.get("heat_pump_climate_entity")
    svc = (row.get("heat_pump_sg_ready_service") or "").strip()
    return bool(r1 and r2) or bool(cl) or bool(svc)


def _derive_charge_mode(
    charger_cfg: dict[str, Any],
    full_config: dict[str, Any],
    hass: HomeAssistant,
) -> str:
    """Derive a Charge mode (#277) from the legacy four-toggle state.

    Decision tree (matches ``docs/plans/2026-05-30_ev_charge_mode_consolidation.md``):
        ev_charging_mode == "now"             → always_max
        ev_charging_mode == "off"             → off
        ev_charging_mode == "auto" + tariff   → solar_plus_cheap
        ev_charging_mode in (pv, auto) + no night → solar_only
        otherwise                              → min_plus_solar  (catch-all default)

    Reads the per-charger switch state where available (the canonical
    location since #255) and falls back to the global / config dict
    for legacy installs. The two switches we consult are
    ``switch.sem_charger_<id>_night_charging`` and
    ``switch.sem_charger_<id>_tariff_optimized``. If a switch hasn't
    been created yet (cold migration before the platform sets up),
    we default to ON for night (the factory default) and OFF for
    tariff (the factory default).
    """
    cid = charger_cfg.get("id", "ev_charger")

    # ev_charging_mode is canonical per-charger as of v4 (#255).
    mode = (
        charger_cfg.get("ev_charging_mode")
        or full_config.get("ev_charging_mode")
        or "pv"
    )

    # Night switch — per-charger canonical, fall back to global, then
    # to the factory default (ON).
    night_eid = f"switch.sem_charger_{cid}_night_charging"
    if hass.states.get(night_eid) is not None:
        night = hass.states.is_state(night_eid, "on")
    elif hass.states.get("switch.sem_night_charging") is not None:
        night = hass.states.is_state("switch.sem_night_charging", "on")
    else:
        night = True  # factory default

    # Tariff switch — per-charger only; the global was never created.
    # Default OFF when missing (the factory default).
    tariff_eid = f"switch.sem_charger_{cid}_tariff_optimized"
    if hass.states.get(tariff_eid) is not None:
        tariff = hass.states.is_state(tariff_eid, "on")
    else:
        tariff = False

    if mode == "now":
        return "always_max"
    if mode == "off":
        return "off"
    # Tariff-on expresses cheap-hour intent regardless of which legacy
    # mode the user picked (auto / pv / self_consumption all preserve
    # it). Migrating those users to solar_only would silently lose
    # their tariff preference.
    if mode in ("pv", "auto", "self_consumption") and tariff:
        return "solar_plus_cheap"
    if mode in ("pv", "auto", "self_consumption") and not night:
        return "solar_only"
    # Catch-all — covers minpv (which always pulls Min from grid, so
    # never maps to solar_only regardless of night flag) and any
    # unrecognised mode value.
    from .consts.ev_charge_modes import DEFAULT_EV_CHARGE_MODE
    return DEFAULT_EV_CHARGE_MODE


def _migrate_legacy_arbitrage_mode(hass: HomeAssistant, entry: SEMConfigEntry) -> None:
    """(#930) Make a stored ``allow_arbitrage`` mode the explicit permission
    it always meant, ONCE, on disk.

    The mode left the selector in v1.7.3 and ``migrate_mode()`` has read it
    as ``auto`` + ``may_export=True`` ever since — but only ephemerally, inside
    ``effective_permissions()``, so the stored value never went away. And
    ``consts/battery_modes.py`` short-circuits that legacy value past BOTH
    master switches unless ``may_export`` was explicitly set False: a battery
    still carrying it kept selling under a switch that read "off". Written
    down as the permission, the master switches apply to it like every other
    battery, and the user's revocation (an explicit False) is left alone.

    Idempotent: acts only while the legacy value is present in options or
    data; a key living only in read-only ``entry.data`` is overridden from
    options, which win the merge.
    """
    opts = {**entry.options}
    merged = {**entry.data, **opts}
    perms = dict(opts.get("battery_permissions") or {})
    changed = False
    legacy = "allow_arbitrage"
    if str(merged.get("battery_mode") or "").lower() == legacy:
        opts["battery_mode"] = "auto"
        changed = True
    modes = merged.get("battery_modes")
    if isinstance(modes, list) and any(
            str(m or "").lower() == legacy for m in modes):
        opts["battery_modes"] = [
            "auto" if str(m or "").lower() == legacy else m for m in modes]
        changed = True
    if not changed:
        return
    # the permission the mode stood for — never overwriting a revocation
    if perms.get("may_export") is None:
        perms["may_export"] = True
    opts["battery_permissions"] = perms
    hass.config_entries.async_update_entry(entry, options=opts)
    _LOGGER.warning(
        "(#930) migrated the retired 'allow_arbitrage' battery mode to auto "
        "with an explicit may_export=%s — the arbitrage master switch applies "
        "to this battery from now on", perms.get("may_export"),
    )


def _move_battery_help_to_chargers(opts: dict[str, Any]) -> tuple[Any, ...]:
    """(#1381) The install-wide "May the battery help charge the car?" is
    gone; the charger's own switch is the one answer. Pure, on an options
    dict: returns ``(opts, changed)``.

    * install switch OFF → every charger's help goes OFF (and its per-charger
      "never" is set), so nothing that was forbidden becomes allowed;
    * install switch ON or unset → each charger keeps what it had;
    * either way the old key leaves ``battery_permissions``.

    Idempotent: once the key is gone there is nothing to move.
    """
    perms = opts.get("battery_permissions")
    if not isinstance(perms, dict) or "may_assist_ev" not in perms:
        return opts, False
    install = perms.get("may_assist_ev")
    new_perms = {k: v for k, v in perms.items() if k != "may_assist_ev"}
    out = {**opts, "battery_permissions": new_perms}
    if install is False:
        chargers = []
        for charger in (opts.get("ev_chargers") or []):
            c = dict(charger) if isinstance(charger, dict) else charger
            if isinstance(c, dict):
                apply_user_mode_write(c, BATTERY_HELP_KEY, False)
                c["ev_battery_may_assist"] = False
            chargers.append(c)
        out["ev_chargers"] = chargers
    return out, True


def _migrate_battery_help_to_chargers(hass: HomeAssistant, entry: SEMConfigEntry) -> None:
    """(#1381) Run ``_move_battery_help_to_chargers`` once on the entry."""
    merged = {**entry.data, **entry.options}
    if "may_assist_ev" not in (merged.get("battery_permissions") or {}):
        return
    opts = {**entry.options}
    if "battery_permissions" not in opts:
        opts["battery_permissions"] = dict(merged.get("battery_permissions") or {})
    if "ev_chargers" not in opts and merged.get("ev_chargers") is not None:
        opts["ev_chargers"] = merged.get("ev_chargers")
    new, changed = _move_battery_help_to_chargers(opts)
    if not changed:
        return
    hass.config_entries.async_update_entry(entry, options=new)
    _LOGGER.warning(
        "(#1381) battery help now lives on each charger; the install-wide "
        "switch was %s, so %s",
        "OFF" if (merged.get("battery_permissions") or {}).get("may_assist_ev") is False else "ON",
        "every charger's battery help is now off"
        if (merged.get("battery_permissions") or {}).get("may_assist_ev") is False
        else "each charger keeps its own setting",
    )


def _migrate_limit_surplus_to_max(hass: HomeAssistant, entry: SEMConfigEntry) -> None:
    """Fold the removed ev_limit_surplus switch (#235) into the Max ceiling (#245).

    Users who had limit-surplus ON get Max set to their current target so surplus
    still stops there; the legacy key is then dropped. Idempotent — only acts while
    the key is present. Default-OFF users (the norm) get no change: Max stays unset
    → full → "charge freely from sun", exactly as before.
    """
    opts = {**entry.options}
    data = entry.data
    changed = False

    # Global scope (the switch persisted to options, but read data too for safety).
    # `entry.data` is read-only here, so a key living only in data can't be removed;
    # skip it once Max is already populated to avoid re-running (and log spam) forever.
    if "ev_limit_surplus" in opts or (
        "ev_limit_surplus" in data
        and opts.get("daily_ev_target_max") is None
        and opts.get("ev_target_soc_max") is None
    ):
        if bool(opts.get("ev_limit_surplus", data.get("ev_limit_surplus"))):
            cur_kwh = opts.get("daily_ev_target", data.get("daily_ev_target"))
            if cur_kwh is not None and opts.get("daily_ev_target_max") is None:
                opts["daily_ev_target_max"] = cur_kwh
            cur_soc = opts.get("ev_target_soc", data.get("ev_target_soc"))
            if cur_soc is not None and opts.get("ev_target_soc_max") is None:
                opts["ev_target_soc_max"] = cur_soc
        opts.pop("ev_limit_surplus", None)
        changed = True

    # Per-charger scope.
    chargers = opts.get("ev_chargers")
    if isinstance(chargers, list):
        new_chargers = []
        per_changed = False
        for c in chargers:
            if isinstance(c, dict) and "ev_limit_surplus" in c:
                c = dict(c)
                if bool(c.pop("ev_limit_surplus")):
                    if c.get("daily_ev_target") is not None and c.get("daily_ev_target_max") is None:
                        c["daily_ev_target_max"] = c["daily_ev_target"]
                    if c.get("ev_target_soc") is not None and c.get("ev_target_soc_max") is None:
                        c["ev_target_soc_max"] = c["ev_target_soc"]
                per_changed = True
            new_chargers.append(c)
        if per_changed:
            opts["ev_chargers"] = new_chargers
            changed = True

    if changed:
        hass.config_entries.async_update_entry(entry, options=opts)
        _LOGGER.info("Folded ev_limit_surplus into the Max charge ceiling (#245)")


def stable_discovered_charger_id(discovered: Dict[str, Any]) -> str:
    """Build a deterministic, storage-safe ID from registry identity."""
    import hashlib
    import re

    platform = str(discovered.get("_platform") or "ev_charger").lower()
    platform = re.sub(r"[^a-z0-9_]+", "_", platform).strip("_") or "ev_charger"
    identity = str(
        discovered.get("_device_id")
        or discovered.get("ev_current_control_entity")
        or discovered.get("ev_charging_power_sensor")
        or platform
    )
    digest = hashlib.sha256(f"{platform}:{identity}".encode()).hexdigest()[:10]
    return f"{platform}_{digest}"


def build_discovered_charger_storage(
    entry_data: Dict[str, Any],
    entry_options: Dict[str, Any],
    discovered: Dict[str, Any],
) -> tuple[Dict[str, Any], Dict[str, Any], List[Dict[str, Any]]]:
    """Return matching data/options payloads for one discovered charger."""
    charger = {
        key: value
        for key, value in discovered.items()
        if not key.startswith("_") and value is not None
    }
    charger["id"] = stable_discovered_charger_id(discovered)
    platform = str(discovered.get("_platform") or "EV").split("_", 1)[0]
    charger["name"] = f"{platform.title()} Charger"
    chargers = [charger]
    return (
        {**dict(entry_data or {}), "ev_chargers": chargers},
        {**dict(entry_options or {}), "ev_chargers": chargers},
        chargers,
    )


def _online_twin_from_registry(hass: HomeAssistant, offline_eid: str) -> str | None:
    """(#886) The online current-control twin of a persisted offline register,
    resolved through the entity registry (same device). ``None`` when the
    device is gone or exposes no live counterpart. The registry is persisted,
    so the twin is found regardless of the charger integration's load order."""
    from homeassistant.helpers import entity_registry as er
    from .hardware_detection import _online_current_control
    reg = er.async_get(hass)
    ent = reg.async_get(offline_eid)
    if ent is None or not getattr(ent, "device_id", None):
        return None
    siblings = [e for e in reg.entities.values()
                if e.device_id == ent.device_id]
    return _online_current_control(offline_eid, siblings)


def _heal_offline_current_control_in_list(hass: HomeAssistant, chargers: Any) -> list[Any] | None:
    """(#886, bug class 56) Repair chargers already PERSISTED with an offline
    fallback register as ``ev_current_control_entity`` — bound by pre-fix
    detection. Detection only re-runs when NO charger is configured, so an
    adopted install never self-corrects; this heals the stored list once, at
    setup, idempotently. Returns a new list if anything changed, else ``None``.

    Unlike the detection-time guard (which may drop the binding — it is only
    choosing whether to configure control at all), the heal ONLY swaps to a
    found online twin. It never drops: silently disabling an already-working
    charger's control on a registry read would be a heavier, harder-to-notice
    change than the mis-binding it repairs. In practice the twin is always
    present (the reporter's JuiceBox exposes both), so the swap is clean."""
    if not chargers:
        return None
    changed = False
    healed = []
    for c in chargers:
        if not isinstance(c, dict):
            healed.append(c)
            continue
        eid = c.get("ev_current_control_entity")
        if not eid or "offline" not in str(eid).lower():
            healed.append(c)
            continue
        online = _online_twin_from_registry(hass, str(eid))
        if online:
            new_c = dict(c)
            new_c["ev_current_control_entity"] = online
            healed.append(new_c)
            changed = True
        else:
            _LOGGER.warning(
                "Charger %s binds an offline current-control register (%s) and "
                "no online twin was found in the registry — leaving it in place; "
                "re-run charger auto-detection to fix (#886).",
                c.get("id", "?"), eid,
            )
            healed.append(c)
    return healed if changed else None


def _drop_meters_saved_as_chargers(hass: HomeAssistant, chargers: Any) -> list[Any] | None:
    """(#1036, bug class 114) Remove a meter that setup SAVED as the charger.

    Before #1036, detection took Easee's Equalizer — a grid meter — as the
    first charger, and zero-config setup saves the first charger it finds.
    Detection re-runs only when NO charger is configured, so that install
    never corrects itself: it keeps reading the grid import as EV power and
    keeps steering the meter.

    Only SEM's own save is removed: a charger that binds no role only a
    charger has, whose power sensor is still the meter's, and whose id is
    the one setup gave that meter — or, saved before v1.7.5, whose stored
    ``_device_id`` is the meter's. A charger the user pointed at a role, or
    at another power sensor, is left alone. When the list is then empty,
    setup's own discovery runs again and saves the real charger. Returns a
    new list if anything changed, else ``None``."""
    from .hardware_detection import (
        _CHARGER_ONLY_ROLES,
        discover_all_ev_chargers_from_registry,
    )
    suspects = [c for c in chargers or []
                if isinstance(c, dict)
                and not any(c.get(r) for r in _CHARGER_ONLY_ROLES)]
    if not suspects:
        return None
    meters: List[Dict[str, Any]] = []
    discover_all_ev_chargers_from_registry(hass, meters_out=meters)
    def _is_this_meter(c: dict[str, Any], m: dict[str, Any]) -> bool:
        if (c.get("ev_charging_power_sensor") or None) not in (
                None, m.get("ev_charging_power_sensor")):
            return False
        return (c.get("id") == stable_discovered_charger_id(m)
                or (bool(c.get("_device_id"))
                    and c.get("_device_id") == m.get("_device_id")))

    dropped = [c for c in suspects if any(_is_this_meter(c, m) for m in meters)]
    if not dropped:
        return None
    _LOGGER.warning(
        "Removed saved EV charger(s) %s: a meter beside a charger, not a "
        "charger (#1036).", sorted(str(c.get("id")) for c in dropped))
    return [c for c in chargers if not any(c is d for d in dropped)]


def _drop_flat_wiring_of_a_removed_first(hass: HomeAssistant, entry: ConfigEntry | SEMConfigEntry, cards: list[dict[str, Any]] | None = None, *,
                                         data: Any = None, options: dict[str, Any] | None = None,
                                         why: str = "") -> Optional[Dict[str, Any]]:
    """(#1154, bug class 147) Clear the flat charger keys that no longer
    belong to the first charger.

    The setup wizard copied the first charger's power sensor, current
    control, current service and start/stop switch to the flat top-level
    keys, and the builder lets the first charger take a key its card lacks
    from there. When the first charger goes, the next one becomes first and
    would read — and drive — the removed box. So every path that removes it
    asks this: the config card's ✕ (``remove_charger``), the Configure
    dialog's remove, and setup, which runs after the starts' repairs (the
    refs folding a half card, #1036's meter drop) and also clears a save
    made before this fix.

    ``data``/``options`` are the stores about to be written (default: the
    entry's) and ``cards`` the charger list they hold. Returns
    ``{"data": …, "options": …}`` with the stale keys removed from both (a
    key left in one store shows through the merge), or None when nothing is
    stale."""
    from .charger_refs import (
        LEGACY_KEY, registry_device_of, stale_flat_wiring, without_flat_wiring,
    )
    data = dict(entry.data or {}) if data is None else dict(data)
    options = dict(entry.options or {}) if options is None else dict(options)
    if cards is None:
        cards = options[LEGACY_KEY] if LEGACY_KEY in options else data.get(LEGACY_KEY)
    stale = stale_flat_wiring(data, options, cards, registry_device_of(hass))
    if not stale:
        return None
    _LOGGER.warning(
        "%sThe saved charger keys %s belong to a charger that is no longer "
        "the first one; cleared so the first charger does not read or drive "
        "that box (#1154).", f"{why}: " if why else "", sorted(stale))
    return {"data": without_flat_wiring(data) or data,
            "options": without_flat_wiring(options) or options}


#: (#1126) What a saved charger reads its power from and drives. The heal
#: below fills the state sensors only when each of these is what detection
#: finds today. The charger refs ask the same list before they add one
#: (#1151).
from .charger_refs import STATE_MUST_MATCH as _STATE_HEAL_MUST_MATCH  # noqa: E402


def _holds_a_link_as_charging(hass: HomeAssistant, charger: dict[str, Any]) -> bool:
    """(#1142) A save with no plug sensor whose charging sensor says only
    that the box is online: what setup picked for a Zaptec before #1142.
    The forms ask for both sensors, so only SEM's own save looks like this.

    (#1577) Or only that a car is plugged in: a "Car connected" sensor
    that setup took for the charge before #1577."""
    eid = str(charger.get("ev_charging_sensor") or "")
    if charger.get("ev_connected_sensor") or not eid:
        return False
    from homeassistant.helpers import entity_registry as er
    from .hardware_detection import never_says_charging
    entry = er.async_get(hass).async_get(eid)
    return entry is not None and never_says_charging(entry)


def _own_saves(hass: HomeAssistant) -> Dict[str, Dict[str, Any]]:
    """What setup saves for each box detection finds, by the id it gives
    it (a brand path; setup never saves a charger only the roles found,
    #1032). A saved charger with one of these ids is SEM's own save. The
    heal below and the charger refs' plug check (#1152) read this one rule."""
    from .hardware_detection import discover_all_ev_chargers_from_registry
    return {stable_discovered_charger_id(d): d
            for d in discover_all_ev_chargers_from_registry(hass)
            if d.get("_found_by") != "roles"}


def _fill_state_sensors_of_own_save(hass: HomeAssistant, chargers: Any) -> list[Any] | None:
    """(#1126, bug class 145) Give a charger SEM saved itself the plug and
    charging sensors detection now finds.

    Before #1126 detection read no Peblar state sensor (``device_class:
    enum``), and zero-config setup saved the Peblar without one, so SEM
    never saw a car plugged in. Detection re-runs only when NO charger is
    configured, so that install never corrects itself.

    Only SEM's own save — the id setup gives that box, from a brand path
    (setup never saves a charger only the roles found, #1032) — with
    NEITHER sensor is touched. Its power reading and controls that differ
    from what detection finds today are replaced (#1134) — never dropped:
    when either side is empty for a key, the save is left. Then the two
    empty sensor keys are filled. The forms require both sensors, so a charger the user
    set up is never a suspect.

    (#1142) A save whose only sensor is a link sensor as the charging
    sensor (a Zaptec's "Charger", on while the box is online) counts as
    having none: its charging sensor is replaced by what detection finds,
    or removed when detection finds none or a control does not match.
    Returns a new list if anything changed, else ``None``."""
    keys = ("ev_connected_sensor", "ev_charging_sensor")
    linked = [c for c in chargers or []
              if isinstance(c, dict) and c.get("id")
              and _holds_a_link_as_charging(hass, c)]
    suspects = [c for c in chargers or []
                if isinstance(c, dict) and c.get("id")
                and not any(c.get(k) for k in keys)] + linked
    if not suspects:
        return None
    found = _own_saves(hass)
    healed = []
    filled = []
    changed = False
    for c in chargers:
        d = found.get(c.get("id")) if any(c is s for s in suspects) else None
        # (#1142) a link sensor never says a car charges: an own save loses
        # it even when its controls keep the rest of the heal away
        link = d is not None and any(c is x for x in linked)
        swap = {}
        if d:
            differ = [k for k in _STATE_HEAL_MUST_MATCH
                      if (c.get(k) or None) != (d.get(k) or None)]
            if any(not d.get(k) or not c.get(k) for k in differ):
                _LOGGER.warning(
                    "Saved EV charger %s has no plug or charging sensor, and "
                    "a control it cannot match to detection; no sensor is "
                    "added. Set the charger up again to fix it (#1126).",
                    c.get("id"))
                d = None
            else:
                swap = {k: d[k] for k in differ}
        add = {k: d[k] for k in keys if d and d.get(k)}
        if add or swap or link:
            if swap:
                _LOGGER.warning(
                    "Saved EV charger %s: replaced %s with what detection "
                    "finds now (#1134).", c.get("id"),
                    {k: c.get(k) for k in swap})
            if link:
                _LOGGER.warning(
                    "Saved EV charger %s: %s says the charger is online or a "
                    "car is plugged in, not that a car charges; no longer "
                    "read as charging (#1142, #1577).",
                    c.get("id"), c.get("ev_charging_sensor"))
            c = {**c, **swap, **add}
            if link and "ev_charging_sensor" not in add:
                c.pop("ev_charging_sensor", None)
            if add:
                filled.append(str(c.get("id")))
            changed = True
        healed.append(c)
    if not changed:
        return None
    if filled:
        _LOGGER.warning(
            "Added the plug and charging sensors detection finds to saved EV "
            "charger(s) %s (#1126).", sorted(filled))
    return healed


# (#638) The kill-switch's unique_id is ``sem_{key}``, so renaming the
# planner mints a new identity. Left alone HA would register a SECOND
# switch and strand the first as an unavailable orphan — the user would
# see two kill-switches, one of them inert, and the history would stop at
# the upgrade. Carry the registry entry instead.
_ACTUATION_UID_WAS = "sem_overnight_actuation"
_ACTUATION_UID_NOW = "sem_energy_plan_actuation"


def _async_rename_actuation_switch(registry: EntityRegistry) -> None:
    """Move the actuation switch's registry entry onto its new name."""
    old = registry.async_get_entity_id("switch", DOMAIN, _ACTUATION_UID_WAS)
    if not old:
        return
    changes: dict[str, Any]
    changes = {"new_unique_id": _ACTUATION_UID_NOW}
    # The entity_id only moves if it is still the one WE picked. A user who
    # renamed the switch chose that name; carrying the identity keeps their
    # entity alive, and renaming it anyway would break the automations the
    # carry was for.
    if old == f"switch.{_ACTUATION_UID_WAS}":
        changes["new_entity_id"] = f"switch.{_ACTUATION_UID_NOW}"
    _LOGGER.info(
        "#638: carrying the actuation switch across the rename — %s → %s",
        old, changes.get("new_entity_id", old),
    )
    registry.async_update_entity(old, **changes)


# (#923) HA's EnergyManager.async_listen_updates has no unsubscribe, so SEM
# registers ONE listener per hass and looks the live coordinators up when it
# fires — binding it to a coordinator would leak a stale listener per reload.
_ENERGY_PREFS_LISTENER = f"{DOMAIN}_energy_prefs_listener"


async def _async_listen_energy_prefs(hass: HomeAssistant) -> None:
    """Re-read the Energy Dashboard when the user edits it, so a battery or
    EV consumer added there reaches SEM without a restart (#923)."""
    if hass.data.get(_ENERGY_PREFS_LISTENER):
        return
    if "energy" not in hass.config.components:
        return  # nobody can edit the Energy Dashboard without it; re-read on restart
    try:
        from homeassistant.components.energy.data import async_get_manager
        manager = await async_get_manager(hass)
    except Exception as err:  # noqa: BLE001 — no energy manager: re-read on restart
        _LOGGER.debug("Energy Dashboard listener not installed: %s", err)
        return

    async def _on_energy_prefs_updated() -> None:
        for sem_entry in hass.config_entries.async_entries(DOMAIN):
            if sem_entry.state is not ConfigEntryState.LOADED:
                continue
            coordinator = getattr(sem_entry, "runtime_data", None)
            if coordinator is None:
                continue
            try:
                await coordinator.async_initialize_energy_dashboard(quiet=True)
            except Exception as err:  # noqa: BLE001 — never raise into HA's energy save
                _LOGGER.debug("Energy Dashboard re-read after an edit failed: %s", err)

    manager.async_listen_updates(_on_energy_prefs_updated)
    hass.data[_ENERGY_PREFS_LISTENER] = True



#: (#1095) The ways to act, besides a current control, that make a charger
#: one SEM can run. A second charger reads them from its OWN card only, like
#: all of its wiring (#1149, ``hardware_detection.CHARGER_WIRING_KEYS``).
_OWN_CARD_CONTROL_KEYS = ("ev_start_stop_entity", "ev_start_service",
                          "ev_charge_mode_entity")


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """(#1523) Register SEM's actions once, when the integration loads.

    An action is there for as long as Home Assistant runs, with or without
    a config entry. Each handler finds its entry when it is called and says
    so when there is none.
    """
    await _async_register_services(hass)
    await _async_register_phase_services(hass)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: SEMConfigEntry) -> bool:
    """Set up Solar Energy Management from a config entry.

    This follows Home Assistant best practices:
    1. Fast initialization - non-blocking operations deferred
    2. Proper error handling with ConfigEntryNotReady
    3. Graceful degradation for optional features
    4. Actions are registered in ``async_setup``, not here
    """
    _LOGGER.info(
        "Starting Solar Energy Management setup (entry_id: %s, version: %s)",
        entry.entry_id,
        entry.version
    )

    # SEM's shared store: the entity sweep's report and the version. The
    # coordinator is NOT in it; it lives in ``entry.runtime_data`` (#1523).
    hass.data.setdefault(DOMAIN, {})

    # #656 — we're setting up, so the preceding unload was a reload (or an
    # HA start), not a removal. Drop the teardown stash WITHOUT deactivating:
    # the devices it holds are about to be re-registered on a fresh controller,
    # and bouncing a running heat pump on every options change is not a safety
    # improvement.
    _PENDING_LOAD_TEARDOWN.pop(entry.entry_id, None)
    # (#949, #1529) Same reasoning for a charge cap still owed: SEM is
    # back, and the next cycle puts it back from the record.
    _PENDING_CHARGE_CAP_PUT_BACK.pop(entry.entry_id, None)
    _PENDING_EXPORT_RELEASE.pop(entry.entry_id, None)   # (#955) a stale stash never replays
    # (#935) A reload is not an abandonment: the charger stays parked and the
    # fresh cycle decides again in seconds.
    _PENDING_CHARGER_RELEASE.pop(entry.entry_id, None)

    # (#935) Sweep the stores of SEM entries that no longer exist. A removed
    # and re-added install keeps the previous entry id's pair for ever — the
    # .46 rig carried seven pairs and ninety-six version markers — and they
    # make "is this a fresh install?" unanswerable. SEM's OWN files, so they
    # go without asking; what is the user's is offered instead (the Repair
    # below points at `remove_leftovers`).
    hass.async_create_task(_async_sweep_orphan_stores(hass))

    # In-memory SEM log ring buffer for the diagnose surface (#461/#462
    # triage gap on Supervisor installs — no flat log file to tail).
    # Idempotent across reloads. Stored under its own key so code that
    # treats hass.data[DOMAIN] values as coordinators is unaffected.
    from .utils.log_buffer import ensure_attached as _attach_log_buffer
    hass.data[f"{DOMAIN}_log_buffer"] = _attach_log_buffer()

    # Warm the blocking-I/O caches off the event loop (caught live as
    # "Detected blocking call to open" on RienduPre's install): the
    # dashboard translations file and the manifest version are both
    # lazily opened from sync code inside the loop on first use.
    from .utils.translate import preload_translations as _preload_translations
    await hass.async_add_executor_job(_preload_translations)
    await hass.async_add_executor_job(SEMCoordinator._get_version)

    # Fold the removed ev_limit_surplus switch (#235) into the Max ceiling (#245).
    # Idempotent; only acts while the legacy key is present.
    _migrate_limit_surplus_to_max(hass, entry)
    _migrate_legacy_arbitrage_mode(hass, entry)   # (#930)
    _migrate_battery_help_to_chargers(hass, entry)   # (#1381)

    # Heal a poisoned ``options.ev_chargers`` list (#462/#464 follow-up).
    # v1.7.2..v1.7.3-beta.3 builds could leave options with a partial or
    # ghost-ridden charger list that shadows entry.data on the merge below;
    # writer fixes alone don't repair already-corrupted storage. Idempotent:
    # after one healing write the reconcile returns None on every later boot.
    #
    # Ordering note (#476): the heal deliberately runs BEFORE full_config is
    # built and therefore before the EV auto-discovery reseed further down.
    # Heal-first means an options-side ``[]`` clobber is repaired from
    # entry.data before the merged config is evaluated, so the reseed (which
    # only fires when the merged config has no chargers at all) never plants
    # its single ``id: "ev_charger"`` entry on top of a heal-able install.
    # (#1054) A charger is a DEVICE reference; the crawler fills in its
    # roles. ``charger_refs.async_reconcile`` replaces the #462/#464 heal:
    # first start → the old data/options cards become refs (one per device,
    # a half card folded into the complete one); later starts fold any
    # change a writer made to the legacy ``options.ev_chargers`` copy and
    # resolve every ref against the crawler's live answer. ``entry.data``
    # keeps no charger list, so a removed charger cannot be healed back.
    # Runs before full_config is built, as the heal did (#476 ordering).
    try:
        from .charger_refs import async_reconcile as _reconcile_charger_refs
        _reconcile_charger_refs(hass, entry)
    except Exception:  # noqa: BLE001 — the stores stay as they were
        _LOGGER.exception("charger refs: reconcile failed, chargers unchanged")

    # (#886) Repair a charger persisted with its OFFLINE fallback register as
    # ev_current_control_entity (pre-fix JuiceBox detection bound
    # number.*_max_current_offline_* where the online twin belongs). Detection
    # re-runs only when NO charger is configured, so an already-adopted install
    # never self-corrects — swap to the online twin here, once, idempotently.
    try:
        _off_data = _heal_offline_current_control_in_list(
            hass, (entry.data or cast("dict[str, Any]", {})).get("ev_chargers"))
        _off_opts = _heal_offline_current_control_in_list(
            hass, (entry.options or cast("dict[str, Any]", {})).get("ev_chargers"))
        if _off_data is not None or _off_opts is not None:
            _new_data = dict(entry.data or {})
            _new_options = dict(entry.options or {})
            if _off_data is not None:
                _new_data["ev_chargers"] = _off_data
            if _off_opts is not None:
                _new_options["ev_chargers"] = _off_opts
            _LOGGER.warning(
                "Healed offline EV current-control binding(s) to the online "
                "twin (see #886).",
            )
            hass.config_entries.async_update_entry(
                entry, data=_new_data, options=_new_options,
            )
    except Exception as exc:  # noqa: BLE001 — a heal must never block setup
        _LOGGER.debug("Offline current-control heal skipped: %s", exc)

    # (#1036) Remove a meter that zero-config setup saved as the charger
    # (Easee's Equalizer). Runs before ``full_config`` is read, so an emptied
    # list sends this same setup back to discovery for the real charger.
    try:
        _m_data = _drop_meters_saved_as_chargers(
            hass, (entry.data or cast("dict[str, Any]", {})).get("ev_chargers"))
        _m_opts = _drop_meters_saved_as_chargers(
            hass, (entry.options or cast("dict[str, Any]", {})).get("ev_chargers"))
        if _m_data is not None or _m_opts is not None:
            _new_data = dict(entry.data or {})
            _new_options = dict(entry.options or {})
            if _m_data is not None:
                _new_data["ev_chargers"] = _m_data
            if _m_opts is not None:
                _new_options["ev_chargers"] = _m_opts
            hass.config_entries.async_update_entry(
                entry, data=_new_data, options=_new_options,
            )
    except Exception as exc:  # noqa: BLE001 — a heal must never block setup
        _LOGGER.debug("Meter-as-charger heal skipped: %s", exc)

    # (#1126) A charger zero-config setup saved with no plug or charging
    # sensor (a Peblar: its state sensor is ``enum``) gets the ones
    # detection now finds.
    try:
        _s_data = _fill_state_sensors_of_own_save(
            hass, (entry.data or cast("dict[str, Any]", {})).get("ev_chargers"))
        _s_opts = _fill_state_sensors_of_own_save(
            hass, (entry.options or cast("dict[str, Any]", {})).get("ev_chargers"))
        if _s_data is not None or _s_opts is not None:
            _new_data = dict(entry.data or {})
            _new_options = dict(entry.options or {})
            if _s_data is not None:
                _new_data["ev_chargers"] = _s_data
            if _s_opts is not None:
                _new_options["ev_chargers"] = _s_opts
            hass.config_entries.async_update_entry(
                entry, data=_new_data, options=_new_options,
            )
    except Exception as exc:  # noqa: BLE001 — a heal must never block setup
        _LOGGER.debug("State-sensor heal skipped: %s", exc)

    # (#1154) After every repair above that can drop a charger: the flat
    # keys follow the first charger, or they go. Before ``full_config``, so
    # every reader of the flat keys (the builder, the sensor reader, the
    # energy counters) sees the same answer.
    try:
        _flat = _drop_flat_wiring_of_a_removed_first(hass, entry, why="Setup")
        if _flat is not None:
            hass.config_entries.async_update_entry(entry, **_flat)
    except Exception as exc:  # noqa: BLE001 — a heal must never block setup
        _LOGGER.debug("Flat charger keys check skipped: %s", exc)

    # Remove orphaned per-charger set-default button entities — the
    # button itself was retired in v1.7.0-beta.11 (#355 follow-up).
    # Idempotent; only fires on installs that still have the registry
    # entry from a previous version.
    try:
        from homeassistant.helpers import entity_registry as er
        registry: Any
        registry = er.async_get(hass)
        for ent in list(er.async_entries_for_config_entry(registry, entry.entry_id)):
            if ent.domain == "button" and (ent.unique_id or "").endswith(
                "_set_default_target",
            ):
                _LOGGER.info(
                    "Removing retired set-default button %s", ent.entity_id,
                )
                registry.async_remove(ent.entity_id)
    except Exception as exc:  # noqa: BLE001
        _LOGGER.debug("Set-default button cleanup skipped: %s", exc)

    # (#1318) The night window now opens at sunset plus an offset; the
    # "earliest start" number is gone, and so is the forecast night-target
    # switch (a no-op since #440). Idempotent: only installs that still
    # hold the old registry rows see a removal.
    try:
        from homeassistant.helpers import entity_registry as er
        registry = er.async_get(hass)
        _retired = (("number", "night_earliest_start"),
                    ("switch", "smart_night_charging"))
        for ent in list(er.async_entries_for_config_entry(registry, entry.entry_id)):
            uid = ent.unique_id or ""
            if any(ent.domain == dom and uid.endswith(suffix)
                   for dom, suffix in _retired):
                _LOGGER.info("Removing retired entity %s (#1318)", ent.entity_id)
                registry.async_remove(ent.entity_id)
    except Exception as exc:  # noqa: BLE001
        _LOGGER.debug("Retired night entity cleanup skipped: %s", exc)

    # (#638) Carry the kill-switch across the planner's rename. Idempotent;
    # only fires on installs that still hold the pre-rename registry entry.
    try:
        from homeassistant.helpers import entity_registry as er
        _async_rename_actuation_switch(er.async_get(hass))
    except Exception as exc:  # noqa: BLE001
        _LOGGER.debug("Actuation switch rename skipped: %s", exc)

    # Merge entry.data and entry.options for complete configuration
    # (#1518) a dict that can hold the Energy settings' battery size
    # beside its keys, never in them
    full_config = HomeConfig({**entry.data, **entry.options})
    # (#820) another integration's warning that names an entity SEM writes
    # to (a refused set_value) is kept for the diagnose surface
    try:
        from .utils.log_buffer import written_entities as _written_entities
        _buf = hass.data.get(f"{DOMAIN}_log_buffer")
        if hasattr(_buf, "watch"):
            _buf.watch(_written_entities(full_config))  # type: ignore[union-attr]  # a None raises and is caught below
    except Exception:  # noqa: BLE001 — diagnostics never cost a setup
        pass
    _LOGGER.debug("Configuration keys: %s", list(full_config.keys()))

    # The persisted toggles must be resolved BEFORE the coordinator exists.
    # A legacy install records observer/vacation/actuation only in the
    # switch's restore store, which the coordinator cannot see — so it was
    # built on the armed default and stayed armed until the switch platform
    # attached (the 2026-07-18 unprotected-window class, #777). Reading the
    # store here and promoting it into the entry closes that window and
    # ends the install's dependence on a store HA prunes after 7 days.
    from .persisted_flags import promote_persisted_flags
    promote_persisted_flags(hass, entry, full_config)

    # Create coordinator with error handling
    try:
        coordinator: Any
        coordinator = SEMCoordinator(hass, full_config)
        coordinator.config_entry = entry
        _LOGGER.debug("SEMCoordinator created successfully")
    except Exception as err:
        _note_setup_failure(entry.entry_id, "Failed to create coordinator", err)
        raise ConfigEntryNotReady(
            f"Coordinator creation failed: {err}",
            translation_domain=DOMAIN,
            translation_key="setup_failed",
            translation_placeholders={"error": str(err)},
        ) from err

    # Try to initialize from HA Energy Dashboard (HA 2025.12+)
    # This reads sensor configuration from the Energy Dashboard instead of manual config
    _LOGGER.info("Attempting to read sensors from HA Energy Dashboard...")
    try:
        result = await coordinator.async_initialize_energy_dashboard()
        if result:
            _LOGGER.info("Successfully using sensors from HA Energy Dashboard")
        else:
            _LOGGER.info("Energy Dashboard not available or incomplete, using legacy sensor config")
    except Exception as err:
        _LOGGER.warning("Failed to read Energy Dashboard, using legacy config: %s", err, exc_info=True)

    # (#1071) One answer to "one global battery mode select, or one per
    # battery?" — taken BEFORE the first refresh, which already commands the
    # batteries. select.py and number.py build from it, and
    # _per_battery_config reads the store of the controls they build.
    from .coordinator.battery_controls import (
        BATTERY_SLOT_UNITS_KEY, adopt_shared_battery_settings,
        discover_battery_control_slugs,
    )
    coordinator.battery_control_slugs = discover_battery_control_slugs(coordinator)
    # (#1204) …and the battery order their slots are in. A Mode select or
    # reserve number writes its slot in this order, also after the batteries
    # changed and before the reload rebuilds it.
    _slot_units = {**(entry.data or cast("dict[str, Any]", {})), **(entry.options or cast("dict[str, Any]", {}))}.get(
        BATTERY_SLOT_UNITS_KEY)
    coordinator.battery_control_units = (
        tuple(_slot_units) if isinstance(_slot_units, list) else None)
    # (#1171) …and the first start after one shared control: each battery
    # starts on what that control drove, before anything is commanded.
    adopt_shared_battery_settings(
        hass, entry, coordinator, coordinator.battery_control_slugs)
    _LOGGER.debug("Battery controls: %s",
                  ", ".join(coordinator.battery_control_slugs) or "one global")

    # (#1460) The charger fence before anything can write a load: load
    # management (its restore of shed loads) and the first refresh run
    # before the chargers are built below. Published from the charger
    # settings now; replaced by the full set once the devices exist.
    from .features.load_management import (
        charger_config_targets, publish_charger_owned,
    )
    publish_charger_owned(
        hass, entry.entry_id, (), extra=charger_config_targets(full_config))

    # (#1106) Load management BEFORE the first refresh: the first data set
    # is what every entity shows until the next cycle, and without the load
    # manager the billed monthly peak defaulted to 0.0 kW for ~10 s after
    # each restart (PROD 12.–13.10). It only loads its saved state and
    # schedules discovery here; the call further down is then a no-op.
    try:
        await coordinator.async_initialize_load_management(entry)
    except Exception as err:  # noqa: BLE001 — optional feature, as below
        _LOGGER.warning("Load management init before first refresh failed: %s", err)

    # Fetch initial data - this is critical for setup
    _LOGGER.debug("Fetching initial data from coordinator")
    try:
        await coordinator.async_config_entry_first_refresh()
        _LOGGER.info("Initial data fetch successful")
    except Exception as err:
        _note_setup_failure(
            entry.entry_id,
            "Failed to fetch initial data. This may indicate missing sensors "
            "or connectivity issues", err)
        # (#1209) the first cycle loads the store before it can fail
        await _async_end_store(coordinator, "failed setup")
        raise ConfigEntryNotReady(
            f"Could not fetch initial data. Check that all required sensors exist: {err}",
            translation_domain=DOMAIN,
            translation_key="setup_no_first_data",
            translation_placeholders={"error": str(err)},
        ) from err

    # (#1523) The one place the coordinator is kept.
    entry.runtime_data = coordinator
    # (#814) detection evidence report — built once here, refreshed on
    # late discovery, published every cycle.
    coordinator.refresh_detection_report()

    # Version-change detection (v1.6.14): on first setup after an upgrade
    # — HACS pulled new code, HA restarted with it — fire a one-shot
    # persistent notification telling the user to hard-refresh.
    # Background. Lovelace resource URLs include a content-hash
    # cache-bust (``?v={version}-{sha1}``) but the browser's loaded
    # frontend bootstrap still references the OLD URL until the page
    # is hard-reloaded. Soft reload (F5) hits cached bootstrap → loads
    # old sem-localize.js → raw translation keys appear in cards.
    # HA-TEST 2026-05-31 repro: after v1.6.14 deploy the user saw
    # ``TODAY_PLAN_TITLE`` / ``plan_strip_idle`` etc. until Ctrl+Shift+R.
    # Failure here is non-fatal — fire-and-forget the version check.
    try:
        await _maybe_emit_upgrade_notification(hass, entry)
    except Exception as err:  # noqa: BLE001 — defensive: never fail setup over this
        _LOGGER.debug("Version-change notification skipped: %s", err)

    # (#805) Name the charger SEM found but does not manage — and stay
    # quiet on a solar-only install. The old blanket
    # ``ev_charger_not_configured`` nagged every install without a charger
    # and named nothing, so the one reader who owned a wallbox (#803) got
    # no usable signal from it. Retired here; its id is deleted so an
    # upgrading install loses the stale warning.
    ir.async_delete_issue(hass, DOMAIN, "ev_charger_not_configured")
    try:
        # (#1103) SEM's own per-charger numbers carry "charger" in their ids.
        _cands = charger_shaped_devices(
            [st.entity_id for st in hass.states.async_all("switch")
             if not is_sem_entity(hass, st.entity_id)]
            + [st.entity_id for st in hass.states.async_all("number")
               if not is_sem_entity(hass, st.entity_id)]
        )
        _repair: Any
        _repair = unmanaged_charger_repair(full_config, _cands)
    except Exception:  # noqa: BLE001 — a repair never costs a setup
        _repair = None
    if _repair:
        ir.async_create_issue(
            hass,
            DOMAIN,
            "unmanaged_charger_found",
            is_fixable=False,
            is_persistent=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key=_repair["translation_key"],
            translation_placeholders=_repair["placeholders"],
        )
    else:
        ir.async_delete_issue(hass, DOMAIN, "unmanaged_charger_found")

    # Initialize load management (optional feature - don't fail setup if it fails)
    try:
        await coordinator.async_initialize_load_management(entry)
        _LOGGER.info("Load management initialized successfully")

        # Initialize unified device registry (reads Energy Dashboard, syncs to both systems)
        try:
            from .device_registry import UnifiedDeviceRegistry
            from .load_device_discovery import LoadDeviceDiscovery
            discovery = LoadDeviceDiscovery(hass)
            registry = UnifiedDeviceRegistry(
                hass, coordinator._surplus_controller, coordinator._load_manager, discovery
            )
            # (#622) Let every device rebuild (incl. the 35 s delayed
            # re-discovery inside async_initialize) re-apply persisted accrued
            # runtime from storage, so a late-arriving auto-discovered load
            # doesn't reset its daily-target progress to 0 and re-run. Set
            # BEFORE async_initialize so the first refresh already benefits.
            registry._runtime_restore_hook = coordinator._restore_device_runtimes
            await registry.async_initialize()
            coordinator._device_registry = registry
            # (#586) Restore each device's accrued daily runtime NOW — the
            # registry has just (re-)registered the surplus devices, so
            # get_device() can find them. Doing this during
            # async_config_entry_first_refresh (above) was too early: no
            # device existed yet, so on a mid-day restart the accrued
            # "X/Y u op zon vandaag" progress reset to 0 while the target
            # (applied at registration via _apply_goals) survived.
            # (#622) The registry now also re-runs this via _runtime_restore_hook
            # after every async_refresh_devices (incl. the 35 s delayed
            # re-discovery), so this explicit call is belt-and-suspenders: the
            # idempotent restore is a no-op for any device the hook already
            # filled, and it still guarantees a restore for devices present at
            # setup even if the hook wiring changes.
            coordinator._restore_device_runtimes()
            # Tell load manager to skip its own discovery — registry owns the device list
            if coordinator._load_manager:
                coordinator._load_manager._unified_registry_active = True
            _LOGGER.info("Unified device registry initialized with %d devices", len(registry.devices))
        except Exception as err:
            # (#1419) Load management keeps the rows it saved last, each
            # with its Mode; a row it has to add now has none and stays off.
            _LOGGER.warning(
                "Unified device registry init failed (non-critical): %s — "
                "loads keep their last saved Mode; a new one stays Off", err)
            coordinator._device_registry = None

        # Register EV charger(s) as CurrentControlDevice for unified control
        # Solar mode: SurplusController manages by priority
        # Night mode: coordinator manages directly with grid headroom budget
        #
        # Multi-charger support (#112): ev_chargers list in config
        # Backward compat: flat ev_* keys wrapped into list by v2→v3 migration

        # Build charger config list from config + auto-discovery
        ev_chargers_config = list(full_config.get("ev_chargers") or [])
        _charger_wiring: set[str] = set()     # (#1460) the charger fence, below

        # Auto-discover if no chargers configured — only on an install that
        # never had a charger list. (#1054) Once charger refs exist, an empty
        # list is the user's answer: they removed their last charger, and a
        # silent re-discovery put one back (HA-TEST 11.10: X on the go-e, the
        # next start planted the KEBA). The crawler still OFFERS it.
        from .charger_refs import REFS_KEY as _REFS_KEY
        if not ev_chargers_config and _REFS_KEY not in (entry.options or {}):
            ev_auto = {}
            if coordinator._device_registry:
                ev_auto = coordinator._device_registry.discover_ev_charger()
                if ev_auto:
                    _LOGGER.info("Auto-discovered EV charger config: %s", list(ev_auto.keys()))
                    new_data, new_options, ev_chargers_config = (
                        build_discovered_charger_storage(
                            dict(entry.data or {}),
                            dict(entry.options or {}),
                            ev_auto,
                        )
                    )
                    # Persist the same stable list on both sides. Options are
                    # the live source; data is the recovery source used by the
                    # existing storage-healing path if options is clobbered.
                    hass.config_entries.async_update_entry(
                        entry,
                        data=new_data,
                        options=new_options,
                    )
                    full_config["ev_chargers"] = ev_chargers_config
            # Fallback: check flat keys (pre-migration installs)
            if not ev_chargers_config:
                ev_power = full_config.get("ev_charging_power_sensor")
                ev_svc = full_config.get("ev_charger_service")
                ev_ctl = full_config.get("ev_current_control_entity")
                if ev_power and (ev_svc or ev_ctl):
                    ev_chargers_config = [{
                        "id": "ev_charger", "name": "EV Charger",
                        **{k: full_config[k] for k in full_config
                           if k.startswith("ev_") and full_config[k] is not None},
                    }]

        # Register each charger
        from .devices.base import CurrentControlDevice, resolve_max_current
        coordinator._ev_devices = {}

        # Charger-id sanity (#476): every per-charger write path matches on
        # ``id``, and a missing id gets a POSITIONAL fallback below that can
        # collide with a real sibling (two id-less entries both become
        # untargetable; an id-less entry at index 1 collides with a real
        # "ev_charger_1"). Surface both shapes loudly — they are config
        # corruption, not normal states.
        _seen_charger_ids: set[str] = set()
        # (#1154) Setup clears flat keys left by a removed first charger;
        # asked again here so the builder never reads them if that failed.
        from .charger_refs import first_card as _first_card
        from .charger_refs import flat_wiring_is_of, registry_device_of
        _flat_is_first = flat_wiring_is_of(
            _first_card(ev_chargers_config), full_config,
            registry_device_of(hass))
        for idx, charger_cfg in enumerate(ev_chargers_config):
            if not charger_cfg.get("id"):
                _LOGGER.warning(
                    "EV charger at index %d has no 'id' — assigning positional "
                    "fallback 'ev_charger_%d'. Per-charger settings writes can "
                    "misbehave until the entry gets a stable id.",
                    idx, idx,
                )
            # ``or`` (not a get-default) so empty-string/None ids take the
            # positional fallback too — must stay in sync with the
            # coordinator's ``primary_charger_id()`` (#485 H1).
            charger_id = charger_cfg.get("id") or f"ev_charger_{idx}"
            if charger_id in _seen_charger_ids:
                _LOGGER.warning(
                    "Duplicate EV charger id '%s' at index %d — per-charger "
                    "entities and settings writes will target only the first "
                    "charger with this id. Fix the ev_chargers list.",
                    charger_id, idx,
                )
            _seen_charger_ids.add(charger_id)
            charger_name = charger_display_name(hass, charger_cfg, idx)  # (#1053)

            # Resolve config: charger-specific keys, fall back to global config.
            # ``_this`` binds the loop variable at definition time — today every
            # call happens inside the same iteration, but a closure over a loop
            # variable reads whatever the loop last assigned, so deferring one
            # of these calls (into a task, a callback, a comprehension consumed
            # later) would silently resolve the LAST charger's config for every
            # charger. Bound, that failure is impossible rather than merely
            # currently-absent.
            # (#1095, #1149) What names a box — its power sensor, current
            # control, current service with its fields, start/stop, status —
            # a second charger reads from its OWN card only. The flat keys are
            # the first charger's, so a card without one (the config card's
            # new charger, a Zaptec Go with start/stop only) was given the
            # first charger's, and SEM set the first charger's current for it.
            # (#1154) The first charger takes them only while they are its
            # own: once the charger before it was removed they name that box.
            from .hardware_detection import CHARGER_WIRING_KEYS

            def _cfg(key: str, default: int | str | None = None, _this: Any = charger_cfg, _idx: int = idx) -> Any | None:
                v = _this.get(key)
                if v is not None:
                    return v
                if key in CHARGER_WIRING_KEYS and (_idx > 0 or not _flat_is_first):
                    return default
                v = full_config.get(key)
                return v if v is not None else default

            ev_power_entity = _cfg("ev_charging_power_sensor")
            ev_charger_service = _cfg("ev_charger_service")
            ev_service_entity = _cfg("ev_charger_service_entity_id")
            ev_current_entity = _cfg("ev_current_control_entity")
            # (#1144) SEM never writes a whole site's current limit (#804).
            # The refs take it out of a saved card; the first charger's read
            # also falls back to its old flat keys, so it is asked here once
            # more.
            from homeassistant.helpers import entity_registry as _er
            from .hardware_detection import (
                SERVICE_CONTROL_KEYS,
                service_fields,
                site_limit_controls,
            )
            # (#1376) a service saved with no field name is asked by its own
            # fields; one not readable yet is asked again before each write
            # (the device's ``_settle_charger_service``)
            _site = site_limit_controls(
                {k: _cfg(k) for k in ("ev_current_control_entity",
                                      *SERVICE_CONTROL_KEYS)},
                _er.async_get(hass).async_get,
                lambda svc: service_fields(hass, svc))
            if _site:
                _LOGGER.warning(
                    "Charger '%s': %s write a whole site's current limit, not "
                    "this charger's; SEM does not write it (#804, #1144, #1376).",
                    charger_id, {k: _cfg(k) for k in _site})
                if "ev_current_control_entity" in _site:
                    ev_current_entity = None
                if "ev_charger_service" in _site:
                    ev_charger_service = None
                if "ev_charger_service_entity_id" in _site:
                    ev_service_entity = None
            # #604: ``ev_surplus_priority`` is the ONE priority axis (#576).
            # The legacy ``ev_load_priority`` alias is mapped into it by the
            # v15→v16 migration, so the construction-time alias fallback is
            # gone; ``ev_shed_priority`` stays retired (shed = reverse walk,
            # #470 rule preserved by list position).
            ev_priority = int(_cfg("ev_surplus_priority", 3 + idx))  # type: ignore[arg-type]  # a None raises and is caught below

            # Also auto-fill sensor reader config from first charger.
            # (#1125) No power sensor here, on purpose: the reader reads it
            # from the charger's own entry in ``ev_chargers``.
            if idx == 0:
                for key in ("ev_connected_sensor", "ev_charging_sensor", "ev_total_energy_sensor"):
                    if not full_config.get(key) and charger_cfg.get(key):
                        full_config[key] = charger_cfg[key]

            # (#1095) ONE rule for "a charger SEM can run": the crawler's
            # own (``charger_is_complete``) — a power reading and ANY way to
            # act. Setup used to want a current service or a current entity,
            # so a charger the crawler offered with only a charge-mode select
            # or only start/stop (myenergi, Ohme, a Zaptec without current
            # rights) was dropped here and SEM ran nothing.
            # A second charger passes the gate only on its own card (``_cfg``):
            # on the first charger's power and switch it would be built and
            # drive the first charger's box. ONE helper for the gate and the
            # wiring below.
            from .hardware_detection import charger_is_complete
            _resolved = {"ev_charging_power_sensor": ev_power_entity,
                         "ev_charger_service": ev_charger_service,
                         "ev_current_control_entity": ev_current_entity}
            _resolved.update({k: _cfg(k) for k in _OWN_CARD_CONTROL_KEYS})
            if not charger_is_complete(_resolved):
                # (#1149) Say so when the first charger's keys used to fill
                # the gap: that card ran before, on the first charger's box.
                if idx > 0 and charger_is_complete(
                        {k: v or full_config.get(k) for k, v in _resolved.items()}):
                    _LOGGER.warning(
                        "Charger '%s' has no power sensor or control of its "
                        "own, so SEM does not run it. It used to borrow the "
                        "first charger's and drive that charger (#1149).",
                        charger_id)
                else:
                    _LOGGER.debug("Charger %s missing power sensor or control method, skipping", charger_id)
                continue

            # #462 follow-up (generalized in #485 K1): an entity-platform
            # service (number/input_number/select) configured as the
            # charger SERVICE needs a matching writable entity to target.
            # With a wrong-domain target (RienduPre's old config pointed
            # at a SENSOR), every set-current command bounces off the
            # service schema and the charger is silently uncontrollable.
            _svc_domain = str(ev_charger_service or "").strip().lower().split(".", 1)[0]
            if "." in str(ev_charger_service or "") and _svc_domain in (
                "number", "input_number", "select",
            ):
                _svc_target = ev_current_entity or ev_service_entity
                if not _svc_target or not str(_svc_target).startswith(f"{_svc_domain}."):
                    _LOGGER.warning(
                        "Charger '%s': ev_charger_service=%s needs a %s.* "
                        "target entity, but got %s — current commands will "
                        "fail. Set ev_current_control_entity to the "
                        "charger's max-current entity.",
                        charger_id, ev_charger_service, _svc_domain, _svc_target,
                    )

            ev_device: Any
            ev_device = CurrentControlDevice(
                hass=hass,
                device_id=charger_id,
                name=charger_name,
                priority=ev_priority,
                min_current=float(_cfg("ev_min_current", 6)),  # type: ignore[arg-type]  # a None raises and is caught below
                # (#746) one resolver, not a literal per site — see
                # devices.base.resolve_max_current.
                max_current=resolve_max_current(_cfg),
                phases=int(_cfg("ev_phases", 3)),  # type: ignore[arg-type]  # a None raises and is caught below
                voltage=230.0,
                power_entity_id=ev_power_entity,
                charger_service=ev_charger_service,
                charger_service_entity_id=ev_service_entity,
                current_entity_id=ev_current_entity,
            )
            # (#1460) the role the send seam asks: a charger, not a load
            ev_device.is_charger = True
            ev_device.needs_pilot_cycle = _cfg("ev_charger_needs_cycle", False)
            # #546 — failsafe: managed-neutralize by default — SEM arms a LONG
            # non-tripping persisted failsafe that overwrites the box's short
            # built-in one (real P30s won't let it be disabled over UDP). Set
            # keba_arm_failsafe False for boxes that CAN disable it (evcc-style),
            # then a Repair guides the user.
            ev_device.arm_failsafe_enabled = bool(_cfg("keba_arm_failsafe", True))
            ev_device.steady_failsafe = bool(_cfg("keba_steady_failsafe", True))
            # #546 — live offered-current sensor for the EV-OFFER-PROBE.
            ev_device.current_sensor_entity_id = str(_cfg("ev_current_sensor", "") or "")
            # #548 — charger STATUS enum (Wallbox: sensor.*_status). The
            # WallboxAdapter reads this as the authoritative "actually
            # charging?" signal (cloud power lags ~90 s) and to detect
            # app-lock (Eco-Smart / Scheduled / Power-Sharing) so SEM can
            # surface "can't stop" instead of silently failing OFF mode.
            # (#1143) Only THIS card's on a second charger: the flat key is
            # the primary's, and a card with none (a link sensor taken out)
            # would read the first charger's car.
            ev_device.charging_status_entity = str(_cfg("ev_charging_sensor", "") or "")
            # Per-integration charger profile (#82)
            if _cfg("ev_service_param_name"):
                ev_device.service_param_name = _cfg("ev_service_param_name")
            from .utils.service_data import service_extra_data
            ev_device.service_extra_data = service_extra_data(
                _cfg("ev_charger_service_data", ""))
            if _cfg("ev_service_device_id"):
                ev_device.service_device_id = _cfg("ev_service_device_id")
            if _cfg("ev_start_stop_entity"):
                ev_device.start_stop_entity = _cfg("ev_start_stop_entity")
            # (#976) what the current entity's platform implies for control —
            # ONE producer with the coordinator's late retry (the 0 A refusal
            # flag, the OCPP charge-control switch adoption).
            from .hardware_detection import wire_current_entity
            wire_current_entity(hass, ev_device, charger_id, ev_current_entity)
            # (#1015) one current per phase through a service of the
            # charger's own integration — found live, never named
            from .hardware_detection import wire_phase_service
            wire_phase_service(hass, ev_device, charger_id)
            if _cfg("ev_charge_mode_entity"):
                ev_device.charge_mode_entity = _cfg("ev_charge_mode_entity")
                ev_device.charge_mode_start = _cfg("ev_charge_mode_start")
                ev_device.charge_mode_stop = _cfg("ev_charge_mode_stop")
            if _cfg("ev_start_service"):
                ev_device.start_service = _cfg("ev_start_service")
                ev_device.start_service_data = json.loads(cast(str, _cfg("ev_start_service_data", "{}")))
            if _cfg("ev_stop_service"):
                ev_device.stop_service = _cfg("ev_stop_service")
                ev_device.stop_service_data = json.loads(cast(str, _cfg("ev_stop_service_data", "{}")))

            # (#1417) a charger may buy on its own tariff and meter, like a
            # load (#812) — e.g. the heat pump + car meter of a cascade
            # (Messkonzept 12). Its own row only, never the house's flat keys.
            from .coordinator.device_tariff import TARIFF_KEYS, apply_tariff
            apply_tariff(ev_device, {k: charger_cfg.get(k) for k in TARIFF_KEYS
                                     if k in charger_cfg})
            coordinator._surplus_controller.register_device(ev_device)
            coordinator._ev_devices[charger_id] = ev_device
            # (#1460) what this charger's own settings name (its phase
            # switch lives only there), for the charger fence below
            from .features.load_management import charger_wiring_targets
            _charger_wiring.update(charger_wiring_targets(_cfg))
            # (#935) The park debt has to outlive the process that took it —
            # see `_remember_parked`. One store per entry, every charger in
            # it; adopted just below, once, when they are all built.
            ev_device._park_store = _park_store(hass, entry)
            ev_device.charger_id = charger_id
            ev_device.managed_externally = True
            _LOGGER.info(
                "EV charger '%s' registered as CurrentControlDevice "
                "(priority %d, max %dA, service: %s)",
                charger_name, ev_priority,
                int(ev_device.max_current),
                ev_charger_service or ev_current_entity,
            )

            # Defensive: surface dead entity_ids at registration. Each of
            # these configured entities is something SEM will try to write
            # to or read from during the cycle. HA's service calls succeed
            # silently against non-existent entity_ids, so a stale id (e.g.
            # after a Wallbox/KEBA HA-integration upgrade renamed entities
            # under the user) results in SEM commanding nothing and the
            # charger continuing on its own last setpoint — the symptom of
            # #315 / #357 / #462. Logging at WARNING here makes the gap
            # visible in any diagnostics dump or log query.
            _to_check = [
                ("ev_charging_power_sensor", ev_power_entity),
                ("ev_current_control_entity", ev_current_entity),
                ("ev_charger_service_entity_id", ev_service_entity),
                ("ev_start_stop_entity", _cfg("ev_start_stop_entity")),
                ("ev_charge_mode_entity", _cfg("ev_charge_mode_entity")),
            ]
            # (#763 beta.7) Deferred past warm-up: at setup time the
            # upstream integration may simply not have loaded yet, and a
            # false "will silently no-op" here sent a real diagnosis down
            # a dead end. 120 s is comfortably past integration setup.
            def _deferred_entity_check(_now: datetime, _name: str = charger_name,
                                       _cid: str = charger_id,
                                       _chk: tuple[tuple[str, Any | None], ...] = tuple(_to_check),
                                       _svc: Any = ev_charger_service) -> None:
                # (#991) The helper needs the service to tell "one of
                # several handles is missing" from "there is no handle at
                # all" — and to tell a brand service, which is its own
                # transport, from an entity-platform one, which is not.
                _warn_missing_charger_entities(hass, _name, _cid, _chk,
                                               charger_service=_svc)

            from homeassistant.helpers.event import async_call_later
            async_call_later(hass, 120, _deferred_entity_check)

            # Also register in load management for peak shedding (#436:
            # pass per-charger id + name so each ev_chargers[i] gets its
            # own ``load_device_<id>`` entry in self._devices instead of
            # all chargers colliding on a hardcoded ``ev_charger`` key).
            if coordinator._load_manager:
                await coordinator._load_manager.register_ev_charger(
                    current_control_entity=ev_current_entity,
                    power_entity=ev_power_entity,
                    # #576: shed order = the ONE list position. The retired
                    # ``ev_shed_priority`` knob is gone; ``refresh_runtime_config``
                    # already overwrites this every cycle with the drag slot, so
                    # seed it with the same list position here (was a boot-only
                    # discrepancy). Latest-to-charge (highest number) sheds first.
                    priority=ev_priority,
                    is_critical=False,
                    charger_service=ev_charger_service,
                    charger_id=charger_id,
                    charger_name=charger_name,
                    # (#748) hand the stop switch + status sensor to load
                    # management so pattern discovery excludes them instead of
                    # rediscovering the stop switch as a smart plug (the third
                    # duplicate row). Reuse the device's already-resolved values.
                    start_stop_entity=ev_device.start_stop_entity,
                    status_entity=(ev_device.charging_status_entity or None),
                    # (#1148) a charger SEM only starts and stops gets its row
                    # too — with no current control, so a stale one is cleared.
                    start_stop_service=(
                        getattr(ev_device, "start_service", None)
                        or getattr(ev_device, "stop_service", None)),
                    charge_mode_entity=(
                        getattr(ev_device, "charge_mode_entity", None) or None),
                )

        # (#1460) What the chargers own, built here where they are built —
        # with load management on or off. No load, no restore and no load
        # manager writes one of these. Replaced whole on every setup.
        publish_charger_owned(hass, entry.entry_id,
                              coordinator._ev_devices.values(),
                              extra=_charger_wiring)

        # Backward compat: _ev_device points to primary (first) charger
        if coordinator._ev_devices:
            coordinator._ev_device = next(iter(coordinator._ev_devices.values()))
            _LOGGER.info(
                "Registered %d EV charger(s). Primary: %s",
                len(coordinator._ev_devices),
                coordinator._ev_device.name,
            )
        else:
            _LOGGER.debug("EV charger not configured (no power sensor or control method)")

        # (#1139) The charger list is final here; a Repair of a charger or a
        # control entity that left it has nobody left to clear it.
        try:
            # the late retry may still build the primary "ev_charger"
            _late = (not coordinator._ev_devices
                     and _REFS_KEY not in (entry.options or {}))
            _sweep_orphan_charger_repairs(
                hass, coordinator, ev_chargers_config,
                keep_ids=("ev_charger",) if _late else ())
        except Exception:  # noqa: BLE001 — a Repair never costs a setup
            _LOGGER.debug("orphan charger-repair sweep failed", exc_info=True)

        # Register heat pump SG-Ready controller(s) if configured.
        # (#685) The flat heat_pump_* keys are the PRIMARY unit (device_id
        # "heat_pump", untouched compat); additional units come from the
        # ``heat_pumps`` list, same key names per row.
        hp_rows = _heat_pump_rows(full_config)
        hp_registered = 0
        for _row in hp_rows:
            if not _heat_pump_row_controllable(_row):
                continue
            _r1 = _row.get("heat_pump_relay1_entity")
            _r2 = _row.get("heat_pump_relay2_entity")
            _cl = _row.get("heat_pump_climate_entity")
            _svc = (_row.get("heat_pump_sg_ready_service") or "").strip()
            from .config_flow import _parse_service_data
            from .devices.heat_pump_controller import HeatPumpController, STEP_DOWN_OFF
            _svc_data = _parse_service_data(
                _row.get("heat_pump_sg_ready_service_data")) or {}
            hp_extra = HeatPumpController(
                hass=hass,
                device_id=str(_row["id"]),
                name=device_display_name(hass, _row.get("name"), "heat_pump"),
                rated_power=float(_row.get("heat_pump_rated_power", 2000)),
                rated_power_given="heat_pump_rated_power" in _row,
                priority=int(_row.get("heat_pump_priority", 4)),
                relay1_entity_id=_r1,
                relay2_entity_id=_r2,
                climate_entity_id=_cl,
                power_entity_id=_row.get("heat_pump_power_sensor"),
                energy_entity_id=_row.get("heat_pump_energy_sensor"),
                temperature_entity_id=_row.get("heat_pump_temperature_sensor"),
                boost_offset=float(_row.get("heat_pump_boost_offset", 2.0)),
                max_setpoint=float(_row.get("heat_pump_max_setpoint", 55.0)),
                force_on_threshold=float(_row.get("heat_pump_force_on_threshold", 5000)),
                cop=float(_row.get("heat_pump_cop", 3.0)),
                invert_sg_ready=bool(_row.get("heat_pump_invert_sg_ready", False)),
                sg_ready_service=_svc or None,
                sg_ready_service_data=_svc_data,
                sg_ready_state_entity=_row.get("heat_pump_sg_ready_state_entity"),
                relay1_on_value=_row.get("heat_pump_relay1_on_value"),
                relay1_off_value=_row.get("heat_pump_relay1_off_value"),
                relay2_on_value=_row.get("heat_pump_relay2_on_value"),
                relay2_off_value=_row.get("heat_pump_relay2_off_value"),
                step_down=_row.get("heat_pump_step_down") or STEP_DOWN_OFF,
            )
            # (#1081) the heat meter the COP is learned from (read only)
            hp_extra.heat_energy_entity_id = (
                _row.get("heat_pump_heat_energy_sensor") or None)
            # (#1323) …and a step-down SEM left: re-owned from its stored
            # memo, so the next cycle takes it back unless its cause stands.
            _seed_step_down(coordinator, hp_extra)
            # (#914) A reload or an HA restart leaves the relays as SEM had
            # them (#656) — re-own a boost SEM left on, so the next stop path
            # returns the pump to NORMAL. A relay still loading is decided on
            # the first readable cycle (the per-cycle belief sync retries it).
            hp_extra.adopt_if_running()
            # (#812) the pump's own tariff, when its row names one
            from .coordinator.device_tariff import apply_tariff, heat_pump_tariff
            apply_tariff(hp_extra, heat_pump_tariff(_row))
            coordinator._surplus_controller.register_device(hp_extra)
            hp_registered += 1
            _LOGGER.info(
                "Heat pump '%s' registered (id=%s, priority=%d, relay1=%s, "
                "relay2=%s, climate=%s, service=%s)",
                hp_extra.name, _row["id"], hp_extra.priority,
                _r1 or "—", _r2 or "—", _cl or "—", _svc or "—",
            )
        if hp_registered > 1:
            _LOGGER.info("#685: %d heat pumps active", hp_registered)

        # (#1421) Note every charger and heat pump id this setup has: SEM's
        # stores keep their data under it, so a new unit must never get it.
        _note_unit_ids(coordinator, ev_chargers_config, hp_rows)

        # Primary-row visibility (kept from the single-unit era, #432/#437)
        hp_relay1 = full_config.get("heat_pump_relay1_entity")
        hp_relay2 = full_config.get("heat_pump_relay2_entity")
        hp_climate = full_config.get("heat_pump_climate_entity")
        if hp_registered == 0:
            # #432: promote from DEBUG to INFO so users self-diagnosing
            # heat-pump setup see this in the standard log view. Mirrors
            # the success-path INFO above. The detailed config values are
            # the load-bearing diagnostic — if the user expects the heat
            # pump to register but sees this line with all None values,
            # the problem is upstream (config-flow save / migration);
            # if they see real entity ids, the problem is the entity not
            # existing in HA.
            _LOGGER.info(
                "Heat pump NOT registered: relay1=%r relay2=%r climate=%r "
                "(needs either BOTH relays OR a climate entity)",
                hp_relay1, hp_relay2, hp_climate,
            )

        # ── Hot water controller (#454) ─────────────────────────────
        # Mirrors the heat-pump pattern: when user has configured a
        # boiler control entity (water_heater / climate / switch),
        # instantiate HotWaterController + register with SurplusController.
        # Without this block, the dashboard Config tab Hot Water section
        # collects settings that the runtime never reads.
        hw_entity = full_config.get("hot_water_entity") or None
        if hw_entity:
            from .devices.hot_water_controller import HotWaterController
            hw_device = HotWaterController(
                hass=hass,
                device_id="hot_water",
                name=device_display_name(
                    hass, full_config.get("hot_water_name"), "hot_water"),
                rated_power=float(full_config.get("hot_water_rated_power", 2500)),
                rated_power_given="hot_water_rated_power" in full_config,
                priority=int(full_config.get("hot_water_priority", 6)),
                entity_id=hw_entity,
                power_entity_id=full_config.get("hot_water_power_sensor"),
                energy_entity_id=full_config.get("hot_water_energy_sensor"),  # #600
                temperature_entity_id=full_config.get("hot_water_temperature_sensor"),
                min_temperature=float(full_config.get("hot_water_minimum_temperature", 40.0)),
                solar_target_temp=float(full_config.get("hot_water_solar_target", 50.0)),
                legionella_target_temp=float(full_config.get("hot_water_legionella_target", 65.0)),
                legionella_interval_hours=float(full_config.get("hot_water_legionella_interval_hours", 168.0)),
            )
            # (#914) …and a tank SEM left at its boost setpoint. Without this
            # SEM came back believing it idle and the tank reheated to SEM's
            # own setpoint all night, with nothing left to release it.
            hw_device.adopt_if_running()
            coordinator._surplus_controller.register_device(hw_device)
            _seed_legionella_time(coordinator, hw_device)
            _LOGGER.info(
                "Hot water registered (entity=%s, priority=%d, "
                "temp_sensor=%s, solar_target=%.0f°C)",
                hw_entity, hw_device.priority,
                hw_device.temperature_entity_id or "—",
                hw_device.solar_target_temp,
            )
        else:
            _LOGGER.debug(
                "Hot water NOT registered: hot_water_entity not set"
            )

        # (#1409) The registry synced before the heat pump and hot water
        # existed; an Energy-settings row for the same appliance is no second
        # load. Drop it now, not at the 35 s re-discovery.
        _dev_reg = getattr(coordinator, "_device_registry", None)
        if _dev_reg is not None:
            try:
                _dev_reg.drop_direct_twins()
            except Exception:  # noqa: BLE001 — the 35 s re-discovery folds it
                _LOGGER.debug("#1409 twin drop skipped", exc_info=True)

    except Exception:
        # Optional feature — keep setup alive so SEM still loads with
        # solar / EV / battery control. Use ``exception`` so the full
        # stack trace is captured in the log; the previous ``warning``
        # printed only the str() of the error, which made
        # post-incident debugging hard. Downstream code guards every
        # ``coordinator._load_manager`` access with an ``if`` check —
        # leaving it None is a supported state.
        _LOGGER.exception(
            "Load management initialization failed (non-critical). "
            "Load management features will be unavailable."
        )

    # (#1102) Heat pump and hot water register AFTER the registry's restore
    # above, so their day's runtime was skipped and a restart or a settings
    # change reset it to 0. Restore again now that every load exists; a
    # device already filled is left alone.
    try:
        coordinator._restore_device_runtimes()
    except Exception as err:  # noqa: BLE001 — a lost restore never stops setup
        _LOGGER.debug("Late runtime restore skipped: %s", err)

    # (#935) Every charger is built by now, so take back any park a previous
    # lifetime left on the hardware — the reconciler cannot re-derive it
    # (PARK_OFF fires on an edge; an already-empty box at boot is not one).
    # (#1027) A watching SEM adopts nothing; the record waits on disk, and
    # this hook is what the first commanding cycle runs instead. Set FIRST,
    # so no push or cycle below can look for it and find nothing.
    coordinator._readopt_parked_chargers = lambda: hass.async_create_task(
        _async_adopt_parked_chargers(hass, entry, coordinator))

    # (#1027) Every device is built by now, so tell every one of them whether
    # this SEM commands or only watches — BEFORE anything below can claim or
    # release. ``send`` withholds only when the device knows, the documented
    # default is "a device nobody told is a device that acts", and until here
    # the only teller was the per-cycle push. A removal in the window between
    # setup and the first cycle commanded real hardware.
    try:
        coordinator._push_observer_mode_to_devices()
    except Exception as err:  # noqa: BLE001 — never fail a setup over a flag
        # ERROR, not warning: every device is now holding the default, which
        # is "I act", on an install that may be watching shared hardware.
        _LOGGER.error("Could not tell the devices this SEM's mode, so each "
                      "one holds the default and may command: %s", err)

    hass.async_create_task(_async_adopt_parked_chargers(hass, entry, coordinator))

    # (#923) ONE module verdict for every platform: captured here, after the
    # Energy Dashboard read above and before any platform builds entities —
    # so sensor, number, switch, the dashboard and the welcome text can never
    # disagree about what this install has. A verdict that cannot be formed
    # must never fail setup: None means "keep every entity".
    # (#1499) Until here each cycle formed its own verdict (the first refresh
    # commands the battery). From here this one stands: the cycle forms none
    # again, and its last one is dropped, so a failed verdict below still
    # keeps every entity. No await in between, so no cycle sees the gap.
    coordinator._setup_verdict_taken = True
    coordinator.boot_presence = None
    try:
        from .coordinator.install_modules import presence_summary
        coordinator.setup_presence = coordinator.install_presence()
        _LOGGER.info("Install modules: %s", presence_summary(coordinator.setup_presence))
    except Exception as err:  # noqa: BLE001 — no verdict means keep every entity
        coordinator.setup_presence = None
        _LOGGER.warning("Install-modules verdict failed, keeping every entity: %s", err)

    # Setup platforms (critical - must succeed)
    try:
        # (#1204) from here the battery controls hold their places
        coordinator._battery_controls_built = True
        # (#1428) the sweep judges only what the platforms report in THIS run
        from .entity_sweep import start_report
        start_report(hass, entry)
        await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
        _LOGGER.info("Platforms setup completed: %s", PLATFORMS)
        await _async_listen_energy_prefs(hass)
        # (#1428) Nothing SEM made outlives its item: every platform reported
        # the keys it built; ONE sweep removes this entry's other rows. Runs
        # after the platforms, so also right after remove_charger (which
        # reloads the entry). Never fails setup.
        try:
            from .entity_sweep import sweep_stale_entities
            sweep_stale_entities(hass, entry)
        except Exception as exc:  # noqa: BLE001
            _LOGGER.debug("Entity sweep skipped: %s", exc)
        # (#1523) A removed charger or battery keeps its device in HA even
        # though its entities are gone. Sweep those devices too — only ones
        # with no entities and no current charger/battery slot.
        try:
            from .utils.device_sweep import sweep_stale_devices
            removed = await sweep_stale_devices(hass, entry, coordinator)
            if removed:
                _LOGGER.info("Removed %d stale SEM device(s)", removed)
        except Exception as exc:  # noqa: BLE001
            _LOGGER.debug("Device sweep skipped: %s", exc)
    except Exception as err:
        _note_setup_failure(entry.entry_id, "Failed to setup platforms", err)
        from .features.load_management import forget_charger_owned
        forget_charger_owned(hass, entry.entry_id)        # (#1460)
        await _async_end_store(coordinator, "failed setup")   # (#1209)
        raise ConfigEntryNotReady(
            f"Platform setup failed: {err}",
            translation_domain=DOMAIN,
            translation_key="setup_failed",
            translation_placeholders={"error": str(err)},
        ) from err

    # The websocket commands and intents. (#1523) The actions are not
    # registered here: ``async_setup`` did that once.
    try:
        # (#1024) The EV card reads the session list over this command.
        from .session_history import async_register_websocket
        async_register_websocket(hass)
        # (#1083) the Simulation tab's commands; its job stops on unload
        from .simulation_ws import async_register_websocket as _sim_ws
        _sim_ws(hass)
        # (#1084) the Why? card reads the decision log over this command
        from .decision_ws import async_register_websocket as _why_ws
        _why_ws(hass)
        # (#1321) the Plan chart's hourly sun forecast
        from .solar_forecast_ws import async_register_websocket as _sun_ws
        _sun_ws(hass)
        # (#1174) the plain sentences the logbook names a decision with
        from .plain_reasons import async_load_plain_reasons
        await async_load_plain_reasons(hass)
        # (#1086 Part A) Assist explain/write intents — inert until a
        # custom_sentences file exists (docs/USER_GUIDE.md ships one to
        # copy in; SEM does not write it itself, see assist_intents.py).
        from .assist_intents import async_register_intents
        async_register_intents(hass)
        sim_job = getattr(coordinator, "_simulation_job", None)
        if sim_job is not None:
            entry.async_on_unload(lambda: sim_job.cancel(persist=False))
        _LOGGER.debug("Websocket commands and intents registered")
    except Exception as err:
        _LOGGER.warning(
            "Websocket command or intent registration failed "
            "(non-critical): %s.",
            err
        )

    # Register frontend resources (optional - don't fail setup)
    try:
        await _async_register_frontend_resources(hass)
        _LOGGER.debug("Frontend resources registered successfully")
    except Exception as err:
        _LOGGER.warning(
            "Frontend resource registration failed (non-critical): %s. "
            "Custom cards may not be available.",
            err
        )

    # Auto-install card JS files to /config/www/ on startup (#55)
    # Only runs if dashboard was previously generated. On HACS updates,
    # this ensures new cards are available after restart without manual action.
    try:
        await _async_install_card_assets(hass, entry)
    except Exception as err:
        _LOGGER.debug("Card asset installation skipped: %s", err)

    # Register options update listener
    entry.async_on_unload(entry.add_update_listener(async_update_options))

    # #397 first-run welcome: fire a one-shot persistent notification with a
    # link to the dashboard so the user has a starting point instead of
    # bouncing on the 263-entity registry. Gated by the same options-flag
    # pattern the install-dashboard one-shot uses just below — survives HA
    # restarts and never re-fires after the user dismisses it. Skipped on
    # observer mode (test installs don't want notification spam) — read from
    # the RESOLVED config, not entry.data alone: the flag can equally live in
    # options or, on a legacy install, only in the switch's restore store.
    _welcome_fired = entry.options.get("_welcome_notification_fired", False)
    if not _welcome_fired and not full_config.get("observer_mode"):
        try:
            from .features.dashboard_generator import sem_dashboard_path
            await hass.services.async_call(
                "persistent_notification",
                "create",
                {
                    "notification_id": "sem_first_install_welcome",
                    "title": "Solar Energy Management installed",
                    "message": build_welcome_message(
                        full_config, coordinator.setup_presence, sem_dashboard_path(hass)),
                },
                blocking=False,
            )
            # (#1587) no reload: the first setup must not run twice
            _store_marker(hass, entry, _welcome_notification_fired=True)
            _LOGGER.info("SEM first-run welcome notification fired")
        except Exception as err:
            # Non-critical — never fail the setup over a notification.
            _LOGGER.debug("Welcome notification skipped: %s", err)

    # (#1321) once per install: the classic dashboard is retired. Waits for
    # Home Assistant to be started (the lovelace registry exists) and for this
    # setup to finish (the flag write must not reload an entry still starting).
    async def _retire_classic_dashboard(_now: datetime | None = None) -> None:
        from .dashboard_migration import async_retire_classic
        try:
            await async_retire_classic(hass, entry)
        except Exception as err:  # noqa: BLE001 — never fail the setup over a dashboard
            _LOGGER.warning("Classic dashboard retirement failed: %s", err)

    if not entry.options.get("_classic_retired"):
        from homeassistant.helpers.event import async_call_later as _later
        from homeassistant.helpers.start import async_at_started

        @callback
        def _schedule_retirement(_hass: Any = None) -> None:
            entry.async_on_unload(_later(hass, 10, _retire_classic_dashboard))

        entry.async_on_unload(async_at_started(hass, _schedule_retirement))

    # (#1381 D19) One Repair names every automation or script that still
    # sets or tests a charge mode by an old name (HA refuses those on
    # select.select_option). Checked once HA has started, and again after
    # automations or scripts are reloaded.
    from homeassistant.helpers.event import async_call_later as _later_d19
    from homeassistant.helpers.start import async_at_started as _at_started_d19
    from .coordinator.old_mode_names import async_check_old_mode_uses

    async def _async_check_old_mode_names() -> None:
        try:
            await async_check_old_mode_uses(hass)
        except Exception as err:  # noqa: BLE001 — a Repair never breaks setup
            _LOGGER.debug("old charge mode names check failed: %s", err)

    @callback
    def _check_old_mode_names(_arg: Any = None) -> None:
        hass.async_create_task(_async_check_old_mode_names())

    @callback
    def _schedule_old_mode_check(_h: Any = None) -> None:
        entry.async_on_unload(_later_d19(hass, 30, _check_old_mode_names))

    entry.async_on_unload(_at_started_d19(hass, _schedule_old_mode_check))
    for _evt in ("automation_reloaded", "script_reloaded"):
        entry.async_on_unload(hass.bus.async_listen(_evt, _check_old_mode_names))

    # (#1522, #1529) One Repair each names the sensors, the features and
    # the actions this home uses that the next release removes. Checked once
    # HA has started (a reload counts), and again when automations, scripts,
    # a dashboard, SEM's entities or one of those features' switches change.
    try:
        from . import going_away as _going_away
        _going_away.schedule_check(hass, entry)
    except Exception as err:  # noqa: BLE001 — a notice never breaks setup
        _LOGGER.debug("going-away notice not scheduled: %s", err)

    # Schedule post-startup tasks (non-blocking)
    _schedule_post_startup_tasks(hass, entry, full_config, coordinator)

    # One-shot: if the user opted in during the install flow, generate the
    # SEM dashboard right after first setup. The dashboard service schedules
    # an HA restart 5 s after success. A marker in entry.options says it is
    # done; it survives the restart, so the dashboard is built once.
    #
    # (#1587) A first install built it twice and asked for two restarts:
    # storing "welcome said" reloaded SEM, and each setup pass started a
    # timer of its own. Now a marker is stored without a reload, the timer
    # ends with the setup that started it, and when it fires it reads again
    # whether the dashboard is built or being built (a reload while the
    # build runs starts a new timer).
    install_flag = entry.data.get("generate_dashboard_on_install")
    already_generated = entry.options.get("_install_dashboard_generated", False)
    if install_flag and not already_generated:
        _LOGGER.info(
            "Install flow opted in to dashboard generation — scheduling one-shot"
        )

        async def _run_once_install_dashboard(_now: datetime | None = None) -> None:
            if (entry.options.get("_install_dashboard_generated", False)
                    or entry.entry_id in _INSTALL_DASHBOARD_BUILDING):
                return   # built, or being built, while this timer waited
            _INSTALL_DASHBOARD_BUILDING.add(entry.entry_id)
            try:
                await hass.services.async_call(
                    DOMAIN, "generate_dashboard", {}, blocking=True
                )
                _store_marker(hass, entry, _install_dashboard_generated=True)
            except Exception as gen_err:
                _LOGGER.error(
                    "Post-install dashboard generation failed: %s", gen_err
                )
            finally:
                _INSTALL_DASHBOARD_BUILDING.discard(entry.entry_id)

        from homeassistant.helpers.event import async_call_later as _acl
        entry.async_on_unload(_acl(hass, 2, _run_once_install_dashboard))

    _note_setup_ok(entry.entry_id)
    _LOGGER.info("Solar Energy Management integration setup completed successfully")
    return True


#: (#1587) the entries whose first-install dashboard is being built right now
_INSTALL_DASHBOARD_BUILDING: set[str] = set()


def _store_marker(hass: HomeAssistant, entry: SEMConfigEntry, **markers: Any) -> None:
    """(#1587) Store one of SEM's own markers in the entry, without a reload.

    A marker ("welcome said", "dashboard built") changes nothing the running
    SEM reads, so it is no reason to set SEM up again. The options listener
    skips a write whose result it was told to expect (``_skip_options_reload``,
    the way ``dashboard_migration`` stores its own marker).
    """
    new_options = {**entry.options, **markers}
    coordinator = getattr(entry, "runtime_data", None)
    if coordinator is not None:
        coordinator._skip_options_reload = dict(new_options)
    hass.config_entries.async_update_entry(entry, options=new_options)


def _schedule_post_startup_tasks(
    hass: HomeAssistant,
    entry: ConfigEntry,
    full_config: Dict[str, Any],
    coordinator: SEMCoordinator
) -> None:
    """Schedule non-critical tasks to run after Home Assistant has started.

    This prevents blocking the startup process while still ensuring
    these tasks run when the system is ready.
    """
    from homeassistant.helpers.event import async_track_state_added_domain

    @callback
    def _async_post_startup_init(event: Event) -> None:
        """Force a fresh split-grid discovery once HA has finished starting.

        Catches the case where another integration's energy sensor was not yet
        in the registry during async_config_entry_first_refresh(), leaving the
        cache pinned on an any-device pick (issue #166).
        """
        _LOGGER.debug("Running post-startup initialization tasks")
        reader = getattr(coordinator, "_sensor_reader", None)
        if reader is not None:
            reader.invalidate_split_grid_cache()
            hass.async_create_task(coordinator.async_request_refresh())
        # (#915) The detection report is built during first refresh, while
        # other integrations are still loading — every proposal read
        # "not loaded" on a fresh boot of the .46 rig because Huawei's
        # states did not exist yet. Same trap #166 hit for split-grid
        # discovery, same fix: ask again once HA says everything is up.
        try:
            coordinator.refresh_detection_report()
            _LOGGER.info("Detection report rebuilt after startup (judged=%s)",
                         (getattr(coordinator, "_detection_report", None) or {}).get("judged"))
        except Exception:  # noqa: BLE001 — evidence never costs startup
            _LOGGER.debug("post-startup detection refresh failed", exc_info=True)

        async def _prime_service_fields() -> None:
            """(#1054) An integration that registers its services with no
            schema (go-e's set_max_current) names their fields only in its
            services.yaml. Home Assistant loads those descriptions on
            demand; load them once, then read the report again so the
            crawler sees the fields."""
            try:
                from homeassistant.helpers.service import (
                    async_get_all_descriptions,
                )
                await async_get_all_descriptions(hass)
                coordinator.refresh_detection_report()
            except Exception:  # noqa: BLE001 — evidence never costs startup
                _LOGGER.debug("service description prime failed", exc_info=True)

        hass.async_create_task(_prime_service_fields())

    @callback
    def _on_new_sensor(event: Event[Any]) -> None:
        """Re-run split-grid discovery when a grid-shaped sensor appears.

        Triggered for entity additions (old_state is None). Pre-filters by
        substring so the typical firehose of new temperature/humidity/etc.
        sensors does not schedule a coordinator refresh. The authoritative
        pattern check still happens inside _discover_split_grid_power.
        """
        reader = getattr(coordinator, "_sensor_reader", None)
        if reader is None:
            return
        # Only relevant for split-grid setups. Combined-grid users (with
        # ed.grid_import_power set) never enter discovery, so skip them.
        if not getattr(reader, "_uses_split_grid", False):
            return
        disc = getattr(reader, "_split_grid_discovery", None)
        # (#947) a DECLARED pick is settled evidence too — rediscovering it on
        # every new energy-shaped entity is work with no possible new answer.
        if disc is None or disc.get("confidence") in ("declared", "same-device"):
            return  # already locked in, nothing to upgrade
        eid = event.data.get("entity_id", "")
        if not any(hint in eid for hint in GRID_TRIGGER_HINTS):
            return
        _LOGGER.info(
            "New grid-shaped sensor %s appeared — re-running split-grid discovery",
            eid,
        )
        reader.invalidate_split_grid_cache()
        hass.async_create_task(coordinator.async_request_refresh())

    # Schedule tasks to run when Home Assistant is fully started
    hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STARTED, _async_post_startup_init)

    # (#967) Everything that reads the recorder starts HERE, on a task
    # nothing in setup waits for. Home Assistant cancels a setup that
    # overruns its start-up budget, and the cancel is not an exception any
    # of the "never cost us the setup" handlers can catch — SEM simply did
    # not load. Unlike the listener above, this also fires on a reload,
    # where HA is already running and the started event never comes again.
    from .coordinator.recorder_history import run_after_start
    entry.async_on_unload(run_after_start(
        hass, coordinator.async_seed_from_recorder, name="sem recorder seeds",
    ))
    _registry = getattr(coordinator, "_device_registry", None)
    if _registry is not None:
        entry.async_on_unload(run_after_start(
            hass, _registry.async_seed_ratings_from_history,
            name="sem rated-power seed",
        ))
    # (#1083) Tag each finished day for the replay tool, at 00:15. Asleep
    # until the day_tags soak flag is set; it only records.
    try:
        from .coordinator.day_tag_store import DayTagger
        entry.async_on_unload(DayTagger(hass, coordinator).schedule())
        # With the Simulation tab on, catch up after start: days with no
        # tag, and backfilled tags made by an older rule (#1083). Runs
        # after Home Assistant has started, never in setup's await (#967).
        from .coordinator.day_tag_store import simulation_tab_on, start_backfill
        if simulation_tab_on(entry):
            start_backfill(hass, coordinator)
    except Exception:  # noqa: BLE001 — a tagger is never worth the setup
        _LOGGER.debug("day tagger not scheduled", exc_info=True)

    # React live to new sensor entities from other integrations (e.g. DSMR loading
    # after SEM's first refresh). Cheap: only fires on entity creation, not state
    # changes. See plan for issue #166.
    entry.async_on_unload(
        async_track_state_added_domain(hass, "sensor", _on_new_sensor)
    )


async def async_update_options(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Handle options update.

    Skips reload when the change came from a number/switch entity (runtime
    config tweak): those updates already mirrored the value into the
    coordinator's in-memory config, so a full reload (which destroys all
    entities for ~1 s) is wasteful.

    The skip is keyed to the *exact* options payload the entity persisted
    (``_skip_options_reload`` holds that snapshot). A bare boolean used to
    leak — a stale flag from an earlier stepper could swallow a later
    options-FLOW save (e.g. ``vehicle_soc_entity``), which then only took
    effect after a full restart (#245 review #1). Comparing against the
    snapshot makes a flow change (different options) always reload.

    Consumption semantics (#476): the snapshot is kept on a MATCH and
    cleared on a MISMATCH. Two back-to-back runtime writes fire one
    listener invocation each, and both invocations see the final merged
    options — clearing on the first match made the second invocation
    reload spuriously (the exact disruption this mechanism avoids). Keeping
    the snapshot is leak-free: the snapshot always equals the LAST runtime
    write's payload, and HA only fires this listener when options actually
    change, so any externally-saved options either differ from the snapshot
    (→ mismatch → reload + clear) or never produce an event at all.
    """
    coordinator = entry.runtime_data if hasattr(entry, "runtime_data") else None
    snapshot = getattr(coordinator, "_skip_options_reload", None) if coordinator else None
    # #485 G5: only honor a recently-armed snapshot. HA fires this
    # listener for data/title-only entry updates too — there options
    # still equal a snapshot lingering from the last runtime tweak,
    # and matching it would silently swallow a legitimate reload.
    # Non-numeric armed_at (legacy writers, mocks) is treated as fresh.
    # NB: stdlib ``time`` is shadowed by this package's time.py
    # platform under pytest's path insertion — use dt_util timestamps.
    armed_at = getattr(coordinator, "_skip_options_reload_armed_at", None)
    snapshot_fresh = (
        not isinstance(armed_at, (int, float))
        or (dt_util.utcnow().timestamp() - armed_at) <= _SKIP_RELOAD_SNAPSHOT_TTL_S
    )
    if isinstance(snapshot, dict) and snapshot_fresh and dict(entry.options) == snapshot:
        _LOGGER.debug("Options update from runtime tweak — skipping reload")
        return

    if coordinator is not None:
        coordinator._skip_options_reload = None  # stale — clear before reload
    _LOGGER.info("Config options updated, reloading integration")
    await hass.config_entries.async_reload(entry.entry_id)


async def async_remove_config_entry_device(
    hass: HomeAssistant,
    entry: SEMConfigEntry,
    device_entry: "dr.DeviceEntry",
) -> bool:
    """Allow removal of stale devices (quality scale: stale-devices)."""
    return True


async def _async_deactivate_surplus_loads(devices: list[ControllableDevice], reason: str) -> None:
    """Command every SEM-controlled load back to normal (#656).

    Best-effort and never raises: this runs on teardown paths where the
    alternative to swallowing an error is an unattended heating device left
    latched on by an integration that no longer exists.
    """
    if not devices:
        return
    try:
        from .coordinator.surplus_controller import deactivate_devices

        await deactivate_devices(devices, reason)
    except Exception as e:  # noqa: BLE001
        _LOGGER.warning(
            "Could not deactivate SEM-controlled loads on %s "
            "(non-blocking): %s", reason, e,
        )


async def async_remove_entry(hass: HomeAssistant, entry: SEMConfigEntry) -> None:
    """Release any load SEM was still holding when it was removed (#656).

    ``async_unload_entry`` has already run and taken the coordinator out of
    ``hass.data``, so it detached the devices and parked them for us. Without
    this, a hot-water boost temperature, an SG-Ready relay or a SEM-forced
    switch stays commanded indefinitely with nothing left to expire it — and a
    re-install won't fix it either: ``DeviceReconciler`` classifies a
    leftover-ON load as ``external_on`` and deliberately refuses to fight it.
    """
    _SETUP_FAILURES.pop(entry.entry_id, None)   # (#1523) a removed entry counts no tries
    # (#949) The charge pacer's hold, before the loads: a removed SEM that
    # leaves the inverter's max-charge-power at its last cap throttles the
    # battery with nothing left on the system that knows why, and a re-install
    # would capture that cap as the hardware maximum.
    # (#1522) a removed SEM has no "will be removed" notice left to give
    try:
        from . import going_away as _going_away
        _going_away.clear_all(hass)
    except Exception as e:  # noqa: BLE001 — a removal always completes
        _LOGGER.debug("SEM removed: notices not cleared: %s", e)
    # (#935) The wallbox first: it is the one leftover a person meets rather
    # than finds — a box that will not charge and gives no reason.
    for _dev in _PENDING_CHARGER_RELEASE.pop(entry.entry_id, None) or []:
        try:
            said = await _dev.release_to_user(reason="integration removed")
            if said:
                _LOGGER.info("SEM removed: %s", said)
        except Exception as e:  # noqa: BLE001 — a removal always completes
            _LOGGER.warning("SEM removed: charger hand-back failed: %s", e)

    # (#955) the export cut, replayed from the recipes unload stashed — no
    # coordinator, no adapters exist any more; the recipe is the release.
    # (#1495) It waits for the answer: without it a "no" reached only Home
    # Assistant's log, and this said "released" over a limit still cut.
    # The longer wait for every recipe: a removal runs once, and a slow
    # inverter's write is cancelled by a wait cut short.
    from .utils.answered_call import (
        SLOW_ANSWER_TIMEOUT_S, async_call_answered, async_settle_writes)
    # (#1362) a cut still out answers first: the replay would be refused
    # while it is out, and the cut would land after it
    await async_settle_writes(hass, SLOW_ANSWER_TIMEOUT_S)
    for _bid, _rec in (_PENDING_EXPORT_RELEASE.pop(entry.entry_id, None) or {}).items():
        try:
            await async_call_answered(
                hass, _rec["domain"], _rec["service"], dict(_rec.get("data") or {}),
                timeout_s=SLOW_ANSWER_TIMEOUT_S)
            _LOGGER.info("SEM removed: export cut released on %s via %s.%s",
                         _bid, _rec["domain"], _rec["service"])
        except Exception as e:  # noqa: BLE001 — a removal always completes
            _LOGGER.warning(
                "SEM removed: the export limit on %s was NOT put back (%s). "
                "It stays at SEM's cut. Set it back by hand: %s.%s %s",
                _bid, str(e) or type(e).__name__, _rec.get("domain"),
                _rec.get("service"), dict(_rec.get("data") or {}))

    held = _PENDING_CHARGE_CAP_PUT_BACK.pop(entry.entry_id, None)
    if held:
        from .coordinator.retired_charge_cap import async_put_back_on_unload
        said = await async_put_back_on_unload(hass, held, "integration removed")
        if said:
            _LOGGER.info("SEM removed: %s", said)

    devices = _PENDING_LOAD_TEARDOWN.pop(entry.entry_id, None)
    if devices:
        await _async_deactivate_surplus_loads(devices, "integration removed")

    # (#935) ...and then SEM takes its OWN files. Everything below belongs to
    # SEM and to nobody else: this entry's stores, its version marker, its
    # Repairs, and the Lovelace resources pointing at a module that is about
    # to stop existing. What is the USER's — the generated dashboard, the
    # long-term statistics — is deliberately NOT here; it goes through the
    # `remove_leftovers` service, on an explicit choice.
    await _async_take_sems_own_files(hass, entry)


def _refuse_security_mapping(hass: HomeAssistant, *, control_entity: str, control_type: str, service: Any,
                             param: Any, shed_value: Any, restore_value: Any) -> None:
    """(#1443) Raise when a control mapping would reach a security device.

    One predicate (``is_security_control``) judges the whole row: the entity
    of a switch mapping, the service DOMAIN of a service mapping (it has no
    entity to judge) and any entity its parameters carry.
    """
    from .features.load_device_discovery import is_security_control
    row = {
        "type": control_type, "entity": control_entity or None,
        "service": service if control_type == "service" else None,
        "param": param, "shed_value": shed_value, "restore_value": restore_value,
    }
    if is_security_control(hass, row, chosen=True):
        shown = control_entity or service or ""
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="security_device_not_a_load",
            translation_placeholders={"entity": str(shown)},
        )


async def _async_take_sems_own_files(hass: HomeAssistant,
                                     entry: SEMConfigEntry) -> None:
    """(#935) Delete what SEM created, on removal. Never raises."""
    from . import cleanup

    try:
        stores = await cleanup.async_entry_stores_removed(hass, entry.entry_id)
        # Install-wide stores go with the LAST entry only: a second SEM entry
        # still needs the device mappings and the load priorities.
        remaining = [
            e for e in hass.config_entries.async_entries(DOMAIN)
            if e.entry_id != entry.entry_id
        ]
        labels = 0
        repairs = 0
        resources: list[Any] = []
        if not remaining:
            stores += await cleanup.async_delete_stores(
                hass, cleanup.install_wide_store_keys())
            # (#1428) SEM's labels are install-wide too; this entry's rows
            # still carry them (HA clears the rows after this hook)
            labels = cleanup.delete_own_labels(hass, [entry.entry_id])
            # (#1444) Repairs, the card resource row and the notifications
            # are install-wide as well: a second entry still needs the cards
            # and its own Repairs, so they go with the LAST entry only.
            repairs = cleanup.delete_repairs(hass)
            resources = await cleanup.async_deregister_resources(hass)
            cleanup.dismiss_notifications(hass)   # (#1428)
        # (#1428) Entities and SEM's device go with the config entry (Home
        # Assistant removes the entry's registry rows). What stays is the
        # user's by design — say so where a person looks.
        _LOGGER.info(
            "SEM removed: took its own files — %d store(s), %d repair(s), "
            "%d frontend resource(s), %d label(s), its notifications%s. Kept on purpose: "
            "the long-term statistics of SEM's sensors and the generated "
            "dashboard (and the saved copy of the classic one); run "
            "solar_energy_management.remove_leftovers before removing SEM to "
            "delete those too.",
            len(stores), repairs, len(resources), labels,
            "" if remaining else " (last entry: install-wide stores too)")
    except Exception as e:  # noqa: BLE001 — a removal must always complete
        _LOGGER.warning("SEM removed: cleanup incomplete (non-blocking): %s", e)


def _park_store(hass: HomeAssistant, entry: SEMConfigEntry) -> Any | None:
    """(#935) Where "SEM parked this box" lives across restarts."""
    entry_id = str(getattr(entry, "entry_id", "") or "")
    if not entry_id:
        return None
    try:
        from homeassistant.helpers.storage import Store
        return Store(hass, 1, f"sem.parked.{entry_id}")
    except Exception:  # noqa: BLE001
        return None


async def _async_adopt_parked_chargers(hass: HomeAssistant,
                                       entry: SEMConfigEntry,
                                       coordinator: Any) -> None:
    """(#935) Take over the parks a previous lifetime left on the hardware.

    The reconciler cannot re-derive them: PARK_OFF fires on the
    connect→disconnect EDGE, and a box that is already empty at boot is a
    steady state. Without this, park → restart → remove left the charger
    disabled with its own persisted dead-man failsafe holding it at 0 A, and
    nothing left on the system that knew why.

    (#1027) Never while SEM is only watching. The COORDINATOR is asked, not
    the devices: this runs before the first cycle, and a device learns its
    mode on a cycle (``_push_observer_mode_to_devices``) — so a device asked
    here would answer with the default, which is "I act". The record is left
    where it is; the first cycle that can command adopts it.
    """
    if bool(getattr(coordinator, "_observer_mode", False)):
        _LOGGER.info("#1027 — watching only: no charger park adopted, and "
                     "the record is left for a lifetime that can command")
        return
    store = _park_store(hass, entry)
    if store is None:
        return
    try:
        record = await store.async_load() or {}
        ids = record.get("parked") or []
        if not ids:
            return
        for dev in (getattr(coordinator, "_ev_devices", None) or {}).values():
            adopt = getattr(dev, "adopt_park_state", None)
            if callable(adopt):
                adopt(ids)
        _LOGGER.info("#935 — adopted %d charger park(s) this install was "
                     "left with: %s", len(ids), ", ".join(map(str, ids)))
    except Exception as e:  # noqa: BLE001 — never block a setup
        _LOGGER.debug("#935 park adoption skipped: %s", e)


async def _async_say_the_park_is_unpaid(hass: HomeAssistant,
                                        entry: SEMConfigEntry) -> None:
    """(#1027) Name a park this SEM is leaving on the hardware, and why.

    A SEM that only watches hands nothing back — the box may be another
    SEM's, which is what the mode is for. But the record can still name a
    box that an earlier, commanding lifetime of this entry really parked,
    and a removal deletes SEM's own files: after this there is nothing left
    that knows. So the log carries the one fact a person needs when they
    find a charger that will not start, and what to do about it.

    Never raises: a teardown always completes.
    """
    store = _park_store(hass, entry)
    if store is None:
        return
    try:
        record = await store.async_load() or {}
        ids = [str(i) for i in (record.get("parked") or [])]
        if not ids:
            return
        _LOGGER.warning(
            "#1027 — SEM was only watching, so it is leaving %s exactly as "
            "it is: %s. An earlier run of this SEM parked %s box(es), and a "
            "parked box refuses to charge until something says yes. Start a "
            "charge from the charger's own app to clear it.",
            "them" if len(ids) > 1 else "it", ", ".join(ids), len(ids))
    except Exception as e:  # noqa: BLE001 — a teardown always completes
        _LOGGER.debug("#1027 park notice skipped: %s", e)


async def _async_sweep_orphan_stores(hass: HomeAssistant) -> None:
    """(#935) Delete SEM stores whose config entry is gone, and say so.

    Runs on setup rather than on removal, because the install that left them
    behind is the one that could not clean up: every SEM before this change,
    and any removal that never reached ``async_remove_entry`` (a disk full, a
    kill during shutdown). Files SEM does not recognise are never touched —
    they are named in the log and left where they are.
    """
    from . import cleanup

    try:
        live = [e.entry_id for e in hass.config_entries.async_entries(DOMAIN)]
        on_disk = await cleanup.async_existing_store_files(hass)
        orphans = cleanup.orphan_store_keys(on_disk, live)
        if not orphans:
            return
        removed = await cleanup.async_delete_stores(hass, orphans)
        _LOGGER.info(
            "#935 — removed %d store(s) left by a previous SEM install: %s",
            len(removed), ", ".join(removed[:6])
            + ("…" if len(removed) > 6 else ""))
        # What is the USER's cannot be swept: a previous install's dashboard
        # and its long-term statistics are theirs to keep or drop. Say that
        # once, where they will see it, and give them the one-click path.
        from .coordinator.repair_issues import raise_previous_install_leftovers
        raise_previous_install_leftovers(hass, len(removed))
    except Exception as e:  # noqa: BLE001 — a sweep never blocks a setup
        _LOGGER.debug("#935 orphan sweep skipped: %s", e)


async def async_unload_entry(hass: HomeAssistant, entry: SEMConfigEntry) -> bool:
    """Unload a config entry."""
    # (#1523) Home Assistant drops ``runtime_data`` itself after the unload.
    coordinator = getattr(entry, "runtime_data", None)
    if unload_ok := await hass.config_entries.async_unload_platforms(entry, PLATFORMS):
        # Clear the SurplusController's registered device list so a
        # subsequent setup doesn't see the prior cycle's EV / heat-pump
        # / switch devices still in the dispatch table. Each reload
        # would otherwise grow the list. Guarded — coordinator may be
        # missing if setup never completed.
        if coordinator is not None:
            # (#1027) What this LIFETIME was, captured before anything below
            # can change it: ``async_release_batteries_on_unload`` sets
            # observer mode ON part way down (#936), so every gate that asks
            # "did SEM command anything here" must read this variable and not
            # the flag. Read live, a gate moved below that line would answer
            # "watching" for every install and silently stop handing hardware
            # back — with no log and no failing test.
            _was_observer = bool(getattr(coordinator, "_observer_mode", False))
            # (#896) What the load shedder switched off goes back on first:
            # a shed circuit may be the one feeding the router or this host,
            # and nothing is left to restore it once this lifetime is gone.
            # Through the shedder's own observer gate, one write per load.
            _lm = getattr(coordinator, "_load_manager", None)
            if _lm is not None:
                try:
                    await _lm.async_shutdown()
                except Exception as exc:  # noqa: BLE001 — teardown must finish
                    _LOGGER.warning("shed loads not restored on unload: %s", exc)
            _so = getattr(coordinator, "_shed_orphans", None)
            if _so is not None:
                try:
                    await _so.async_shutdown()
                except Exception as exc:  # noqa: BLE001 — teardown must finish
                    _LOGGER.warning("shed loads not restored on unload: %s", exc)
            # The re-adoption hook goes with the lifetime that owns it: it
            # closes over this entry and this coordinator, and a hook left on
            # a coordinator HA is done with keeps both alive.
            try:
                coordinator._readopt_parked_chargers = None
            except Exception:  # noqa: BLE001 — teardown must finish
                pass
            # (#936 — rule, 08.09.2026: "on uninstall SEM should go to
            # observation mode on and then uninstall.") Observer ON first, so
            # nothing still in flight commands anything; then hand back ONLY
            # what SEM itself commanded in this lifetime — a force op it
            # started (#589 Part B: never strand the inverter in a forced
            # mode), a discharge limit it wrote. A battery SEM never
            # commanded, and every battery of a rig that already was in
            # observer mode, is left exactly as found. Before this,
            # command_normal ran on every adapter on every unload, and the
            # .46 observer rig rewrote the SHARED Huawei discharge-limit
            # register (750 → 5000 W) while PROD was holding it. The #908
            # rule, extended from loads to batteries.
            # (#955) The export cut FIRST — same branch structure as the
            # charge cap below and the charger above: a DISABLE hands the inverter back now;
            # a plain RELOAD leaves the cut in place (SEM is back in seconds and
            # the store lets the next lifetime adopt it — releasing here would
            # open the meter for a whole engage hold in a negative hour); a
            # REMOVAL is replayed from async_remove_entry, without the adapters.
            try:
                # (#1496) a write still out answers first, so the saved
                # put-back below knows whether a late cut went out
                from .coordinator.actuate_export import settle_export_write
                await settle_export_write(coordinator)
                if entry.disabled_by is not None:
                    _said = await coordinator.async_release_export_guard(reason="disabled")
                    if _said:
                        _LOGGER.info("%s", _said)
                else:
                    _recipes = coordinator.export_release_recipes()
                    if _recipes:
                        _PENDING_EXPORT_RELEASE[entry.entry_id] = _recipes
            except Exception as exc:  # noqa: BLE001 — teardown must finish
                _LOGGER.warning("export guard hand-back failed on unload: %s", exc)
            # (#935) The charger, on the same "only what SEM commanded"
            # rule and the same branch structure: a reload leaves a parked
            # box parked (SEM is coming back in seconds and will decide
            # again), a disable hands it back now, a removal replays it
            # from async_remove_entry.
            # (#1027) And never while SEM is only watching — the same gate
            # ``async_release_export_guard`` and ``unload_release_reason``
            # already carry. Asked of the LIFETIME (captured above), not of
            # the devices: a device learns its mode on a cycle, and the
            # documented default is "a device nobody told is a device that
            # acts", so a removal between setup and the first cycle would
            # otherwise command real hardware.
            _parked = [] if _was_observer else [
                dev for dev in (getattr(coordinator, "_ev_devices", None)
                                or {}).values()
                if getattr(dev, "_sem_parked", False)
            ]
            if _was_observer:
                # A record can still name a box, written by an earlier
                # lifetime of this entry that really did park it. SEM does
                # not touch it — on shared hardware the box may be another
                # SEM's, and that is the whole point of the mode. But a
                # removal takes SEM's own files with it, so this is the last
                # moment anything can say so. Say it where a person looking
                # for a charger that will not start can find it.
                await _async_say_the_park_is_unpaid(hass, entry)
            if _parked:
                if entry.disabled_by is not None:
                    for _dev in _parked:
                        _said = await _dev.release_to_user(reason="disabled")
                        if _said:
                            _LOGGER.info("SEM disabled: %s", _said)
                else:
                    _PENDING_CHARGER_RELEASE[entry.entry_id] = _parked

            # (#1529) A cap the removed charge pacing left on the charge
            # limit and no cycle has put back yet (observer on, or the
            # integration said no): read from the record when no cycle
            # asked — an observer-only lifetime holds the limit just the same
            _held = None
            try:
                _held = await coordinator._retired_charge_cap_job().pending(
                    coordinator.config.get("battery_max_charge_power_w"),
                    hass)
            except Exception:  # noqa: BLE001 — teardown must finish
                _LOGGER.debug("retired charge cap: unload read failed",
                              exc_info=True)
            if isinstance(_held, tuple) and len(_held) == 3:
                if entry.disabled_by is not None:
                    # Nothing is coming back — hand the limit back now.
                    from .coordinator.retired_charge_cap import (
                        async_put_back_on_unload,
                    )
                    _said = await async_put_back_on_unload(hass, _held, "disabled")
                    if _said:
                        _LOGGER.info("SEM disabled: %s", _said)
                else:
                    # The next start puts it back; a removal replays it.
                    _PENDING_CHARGE_CAP_PUT_BACK[entry.entry_id] = _held

            from .coordinator.battery_adapters.base import (
                async_release_batteries_on_unload,
            )
            for _bid, _what in (await async_release_batteries_on_unload(coordinator)).items():
                _LOGGER.info("Battery adapter %s on unload: %s", _bid, _what)

            # #656 — loads must not be stranded ON when SEM goes away.
            #
            # HA calls this for a reload, a disable AND a removal, and the
            # right answer differs per case:
            #
            # * reload — SEM is coming back in seconds. Turning the hot-water
            #   boost or the SG-Ready relay off here would bounce a running
            #   heating device on every options change (and trip its
            #   compressor anti-short-cycle timer), so don't.
            #   (An HA shutdown/restart never reaches this function at all —
            #   HA fires EVENT_HOMEASSISTANT_STOP → ConfigEntries.
            #   _async_shutdown → entry.async_shutdown(), which does not
            #   unload entries. So no stash is created on that path, and the
            #   load simply stays as it was until SEM comes back up.)
            # * disabled — nothing is coming back. Deactivate now.
            # * removed — HA runs THIS first and then ``async_remove_entry``,
            #   by which point the coordinator is out of ``hass.data``. So the
            #   controller is stashed here and deactivated there. The stash is
            #   dropped by the next ``async_setup_entry`` (i.e. a reload), so a
            #   device list only lingers between an unload and whatever
            #   follows it.
            # (#967) Drop any recorder work this coordinator was still
            # waiting on. A reload during the boot would otherwise leave the
            # old one on the start event beside the new one.
            try:
                coordinator.cancel_pending_recorder_work()
            except Exception:  # noqa: BLE001 — teardown must finish
                _LOGGER.debug("could not cancel pending recorder work")
            # (#1083) a stopped Simulation run is only in the store's memory;
            # the daily store is otherwise saved only when HA stops
            sim_job = getattr(coordinator, "_simulation_job", None)
            if sim_job is not None:
                try:
                    # (#1209) a run still going is kept as cancelled now, not
                    # by the on-unload hook: that runs after the store ends
                    sim_job.cancel(persist=False)
                    await sim_job.async_flush()
                except Exception:  # noqa: BLE001 — teardown must finish
                    _LOGGER.debug("could not save the stopped simulation run")

            sc = getattr(coordinator, "_surplus_controller", None)
            if sc is not None:
                # detach_devices() clears the registry AND hands the devices
                # back, so the reload-leak contract holds on every path below.
                devices = sc.detach_devices()
                if entry.disabled_by is not None:
                    await _async_deactivate_surplus_loads(devices, "disabled")
                elif devices:
                    _PENDING_LOAD_TEARDOWN[entry.entry_id] = devices

            # (#1209) Last: SEM's own store. A reload reads the files, so what
            # this lifetime saved must be on them; and nothing of this
            # lifetime may write after (a removal deletes the files next).
            await _async_end_store(coordinator, "unload")

        from .features.load_management import forget_charger_owned
        forget_charger_owned(hass, entry.entry_id)        # (#1460)

        # (#1523) No action is removed here: they are registered once, in
        # ``async_setup``, and stay for as long as Home Assistant runs.

    return unload_ok


async def _async_end_store(coordinator: Any, why: str) -> None:
    """(#1209) End a lifetime's store: what it holds goes on the file, and
    nothing of it writes after. For an unload and for a setup that failed
    after the store was loaded (HA retries with a new store and never
    unloads this one). Never raises."""
    storage = getattr(coordinator, "_storage", None)
    if storage is None:
        return
    try:
        await storage.async_close()
    except Exception:  # noqa: BLE001 — teardown must finish
        _LOGGER.warning("could not save SEM's store on %s", why, exc_info=True)


#: (#1586) The properties of ``update_device_config`` that are not goals:
#: the three flags, the control mode and the dependency.
_DEVICE_FLAG_PROPERTIES: tuple[str, ...] = ("critical", "controllable", "hands_off")
_DEVICE_OWN_PROPERTIES: tuple[str, ...] = (
    *_DEVICE_FLAG_PROPERTIES, "control_mode", "depends_on")


def _device_goal_properties() -> tuple[str, ...]:
    """(#1586) The goal properties the action takes, from the registry."""
    from .features.device_registry import UnifiedDeviceRegistry
    return tuple(UnifiedDeviceRegistry.ACTION_GOAL_PROPERTIES)


def _register_goal_schema() -> dict[Any, Any]:
    """(#1586) The goal fields ``register_surplus_device`` takes, each with
    its check. The action's schema and its handler both read this table: a
    field in one and not in the other was either refused by Home Assistant
    or taken and dropped.
    """
    return {
        vol.Optional("daily_min_runtime_min"): vol.All(
            vol.Coerce(float), vol.Range(min=0, max=1440)
        ),
        vol.Optional("top_up_policy"): vol.In(
            ["solar_only", "cheap_hours"]
        ),
        vol.Optional("stop_entity"): cv.string,
        vol.Optional("stop_at"): vol.Coerce(float),
        # (#620) max cap + battery tiers
        vol.Optional("daily_max_runtime_min"): vol.All(
            vol.Coerce(float), vol.Range(min=0, max=1440)
        ),
        vol.Optional("battery_assist_enabled"): cv.boolean,
        vol.Optional("battery_eligible_overnight"): cv.boolean,
        # (#1020) a Schedule helper that sets the mode while it is on
        vol.Optional("schedule_entity"): vol.Any(
            "", vol.All(cv.string, vol.Match(r"^schedule\."))),
        vol.Optional("schedule_mode"): vol.In(
            ["", "off", "peak_only", "surplus"]),
        # (#1048) the supply phase the load sits on
        vol.Optional("phase"): vol.In(
            ["L1", "L2", "L3", "3ph", "unknown"]
        ),
    }


def device_config_properties() -> tuple[str, ...]:
    """(#1586) Every property the ``update_device_config`` action takes.

    ONE list for the action's schema and its handler. They used to hold a
    list each: ``hands_off`` (#888) and then the load's own tariff were
    known to the handler and refused by the schema, so the row on the
    Devices screen could not be saved.
    """
    return (*_DEVICE_OWN_PROPERTIES, *_device_goal_properties())


async def _async_register_services(hass: HomeAssistant) -> None:
    """Register the first block of SEM's actions.

    (#1523) Called once, from ``async_setup``. No handler holds a
    coordinator: each asks ``_loaded_coordinator`` when it is called.
    """

    async def async_replan_service(call: ServiceCall) -> None:
        """(#638) Force a fresh energy-day plan on the next cycle."""
        coordinator = _loaded_coordinator(hass)
        coordinator.request_replan()
        _LOGGER.info("Service replan: fresh plan requested")

    async def async_purge_status_history_service(call: ServiceCall) -> None:
        """(#829) Purge SEM's statistics-less status entities.

        Safe by construction: the list is DERIVED from "has no state_class",
        so anything carrying long-term statistics — every energy and power
        sensor — is excluded automatically, including sensors added later.
        """
        coordinator = _loaded_coordinator(hass)
        from .coordinator.retention import run_purge
        days = call.data.get("keep_days")
        if days is None:
            days = coordinator.config.get("status_retention_days", 3)
        purged = await run_purge(hass, days)
        _LOGGER.info(
            "Service purge_status_history: %d SEM status entities, keeping "
            "%s day(s); statistics-bearing sensors untouched",
            len(purged), days,
        )

    async def async_backfill_battery_nights_service(call: ServiceCall) -> None:
        """(#815) Recover the battery's night history from statistics.

        #778's need envelope wants five trainable nights and live recording
        produces one a day, so a fresh install waits a working week to learn
        what its own database usually already proves. This reads the pack's
        cumulative discharge counter and reconstructs the nights in one pass.

        Sounder as well as faster: live recording integrates POWER, so a
        dropped sample loses that energy for good (#837). A counter keeps
        counting while nobody is looking, so missing hours between the
        endpoints cost nothing. Nights SEM measured live are never
        overwritten — live separates house drain from EV assist and export,
        and this cannot.
        """
        coordinator = _loaded_coordinator(hass)
        from .coordinator.night_backfill import run_backfill as _night_backfill

        days = call.data.get("days") or 365
        tracker = getattr(coordinator, "_battery_night", None)
        from .coordinator.coordinator import battery_unseen
        if battery_unseen(coordinator):
            # (#1063) No battery, no battery nights — the recorder skips
            # such a home, so "try again later" would never come true.
            # (#1523) said to the caller, not only to the log
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="backfill_no_battery",
            )
        if tracker is None:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="backfill_not_ready",
            )
        try:
            report = await _night_backfill(
                hass, tracker, coordinator.config, days=int(days))
        except Exception as err:  # noqa: BLE001 — any failure is the caller's answer
            _LOGGER.debug("backfill_battery_nights failed", exc_info=True)
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="backfill_failed",
                translation_placeholders={"error": str(err)},
            ) from err

        if report.get("error"):
            # (#877) The user asked a direct question by pressing a button
            # and the answer outlives the moment: a notification is dismissed
            # and gone, the missing sensor is not. So the refusal goes where
            # unfinished setup lives, naming the sensor and linking the docs
            # section that says why it is needed.
            _missing_text = ", ".join(report.get("missing_counters")
                                      or ["battery discharge energy"])
            try:
                from .coordinator.repair_issues import (
                    raise_battery_night_backfill_blocked,
                )
                raise_battery_night_backfill_blocked(
                    hass, missing=_missing_text)
            except Exception:  # noqa: BLE001 — a repair never fails a service
                pass
            # (#1523) and the caller gets the same answer as an error
            _LOGGER.debug("backfill_battery_nights: %s", report["error"])
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="backfill_blocked",
                translation_placeholders={"missing": _missing_text},
            )

        try:
            coordinator._storage.set_battery_night_state(tracker.to_dict())  # type: ignore[union-attr]  # a None raises and is caught below
            await coordinator._storage.async_save_energy_now()  # type: ignore[union-attr]  # a None raises and is caught below
        except (AttributeError, TypeError, ValueError) as err:
            _LOGGER.warning("backfilled nights not persisted: %s", err)

        # (#877) How many reconstructed nights could close the energy
        # balance. A shortfall is not an error — it is a meter this install
        # does not keep — but it is the difference between a night comparable
        # to a measured one and a night that under-reports the house, so it
        # is said out loud rather than left in a service response nobody
        # reads.
        _recovered = report.get("recovered", 0)
        _balanced = report.get("with_grid_term", 0)
        # (#877) What matters is the history SEM KEEPS. A 365-day rebuild
        # recovers several times ``max_nights``; counting the whole haul
        # reports a shortfall about nights that were pruned seconds later.
        _unbalanced = int(report.get("kept_without_grid_term", 0) or 0)
        _missing = report.get("missing_counters") or []
        _LOGGER.info(
            "Service backfill_battery_nights: %d hour(s) of history from %s; "
            "recovered %d night(s) (%d trainable, %d with the grid's share); "
            "history now %d night(s), %d usable",
            report.get("hours_of_history", 0), report.get("statistic"),
            _recovered, report.get("trainable_recovered", 0), _balanced,
            report.get("nights_total", 0), report.get("usable_total", 0),
        )
        try:
            from .coordinator.repair_issues import (
                clear_battery_night_backfill,
                raise_battery_night_backfill_incomplete,
            )
            if _unbalanced and _missing:
                # A counter this install does not keep — actionable, so it
                # gets the card and names the sensor.
                _LOGGER.warning(
                    "backfill_battery_nights: %d KEPT night(s) could not "
                    "account for the grid's share, so they report only what "
                    "the BATTERY gave and under-state what the house took. "
                    "Missing: %s. The overnight-need estimate reads low "
                    "until those exist.",
                    _unbalanced, ", ".join(_missing),
                )
                raise_battery_night_backfill_incomplete(
                    hass, missing=", ".join(_missing),
                    unbalanced=_unbalanced,
                    recovered=report.get("nights_total", _recovered),
                )
            elif _unbalanced:
                # Every counter exists; those particular nights had a gap in
                # the statistics or a counter reset inside their window.
                # Nothing to add and nothing to fix — raising a card that
                # says "add a sensor" would name a cause we have not
                # established and hand the user an instruction that does not
                # apply (#872's lesson). Say it once, at INFO, and clear any
                # stale card.
                _LOGGER.info(
                    "backfill_battery_nights: %d of the %d kept night(s) "
                    "have no grid share — every counter is configured, so "
                    "those nights had a gap or a counter reset in their "
                    "window. They are treated as the battery's share alone.",
                    _unbalanced, report.get("nights_total", 0),
                )
                clear_battery_night_backfill(hass)
            else:
                # Every leg accounted for — retract any earlier complaint,
                # including one raised before the user added the sensor.
                clear_battery_night_backfill(hass)
        except Exception:  # noqa: BLE001
            pass
        # (2.1 audit, item 8) the result where a person looks, not the log
        try:
            from homeassistant.components import persistent_notification
            persistent_notification.async_create(
                hass,
                (f"Recovered {_recovered} night(s) "
                 f"({report.get('trainable_recovered', 0)} trainable) from "
                 f"{report.get('hours_of_history', 0)} hour(s) of history. "
                 f"Battery-night history now holds "
                 f"{report.get('nights_total', 0)} night(s), "
                 f"{report.get('usable_total', 0)} usable."
                 + ("" if not _unbalanced else
                    f"\n\n⚠️ {_unbalanced} of them could only measure what "
                    f"the battery gave, not what the grid added, so they "
                    f"under-state what your house took overnight — and the "
                    f"spendable-battery figure will read low. Add "
                    f"grid-import and battery-charge energy sensors (and "
                    f"your charger's, if you charge a car) to the Energy "
                    f"Dashboard, then press the button again.")),
                title="SEM: battery-night history rebuilt",
                notification_id="sem_backfill_battery_nights",
            )
        except Exception:  # noqa: BLE001 — a notice never fails the service
            pass
        await coordinator.async_request_refresh()

    try:
        hass.services.async_register(
            DOMAIN, "backfill_battery_nights",
            async_backfill_battery_nights_service)
        _LOGGER.debug("Registered service: %s.backfill_battery_nights", DOMAIN)
    except Exception as err:  # noqa: BLE001
        _LOGGER.error("Failed to register backfill_battery_nights: %s", err)

    try:
        hass.services.async_register(
            DOMAIN, "purge_status_history", async_purge_status_history_service)
        _LOGGER.debug("Registered service: %s.purge_status_history", DOMAIN)
    except Exception as err:  # noqa: BLE001
        _LOGGER.error("Failed to register purge_status_history service: %s", err)

    try:
        hass.services.async_register(DOMAIN, "replan", async_replan_service)
        _LOGGER.debug("Registered service: %s.replan", DOMAIN)
    except Exception as err:  # noqa: BLE001
        _LOGGER.error("Failed to register replan service: %s", err)

    async def async_start_battery_boost(call: ServiceCall) -> None:
        """(#1025) The house battery into this car for this one charge,
        down to a floor. Refused — with the sentence the user gets — when it
        may not start."""
        coordinator = _loaded_coordinator(hass)
        from .coordinator.battery_boost import BoostRefused
        try:
            coordinator.start_battery_boost(
                call.data["charger_id"], call.data.get("floor_soc"))
        except BoostRefused as err:
            # Each key spelled at its raise: the exception block is checked
            # against the keys production raises (#913).
            _p = err.placeholders
            if err.key == "battery_boost_not_permitted":
                raise ServiceValidationError(
                    translation_domain=DOMAIN,
                    translation_key="battery_boost_not_permitted",
                    translation_placeholders=_p) from err
            if err.key == "battery_boost_not_connected":
                raise ServiceValidationError(
                    translation_domain=DOMAIN,
                    translation_key="battery_boost_not_connected",
                    translation_placeholders=_p) from err
            if err.key == "battery_boost_bad_floor":
                raise ServiceValidationError(
                    translation_domain=DOMAIN,
                    translation_key="battery_boost_bad_floor",
                    translation_placeholders=_p) from err
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="charger_not_found",
                translation_placeholders=_p) from err
        await coordinator.async_request_refresh()

    async def async_stop_battery_boost(call: ServiceCall) -> None:
        """(#1025) End the running battery boost."""
        coordinator = _loaded_coordinator(hass)
        coordinator.stop_battery_boost("stopped")
        await coordinator.async_request_refresh()

    try:
        hass.services.async_register(
            DOMAIN, "start_battery_boost", async_start_battery_boost,
            schema=vol.Schema({
                vol.Required("charger_id"): cv.string,
                vol.Optional("floor_soc"): vol.Coerce(float),
            }),
        )
        hass.services.async_register(
            DOMAIN, "stop_battery_boost", async_stop_battery_boost,
            schema=vol.Schema({}),
        )
        _LOGGER.debug("Registered services: %s.start/stop_battery_boost", DOMAIN)
    except Exception as err:  # noqa: BLE001
        _LOGGER.error("Failed to register the battery boost services: %s", err)

    async def async_plan_override_service(call: ServiceCall) -> None:
        """(#1085 Part B) One-off: this device only, for this many
        minutes — then it's gone, even across a restart."""
        coordinator = _loaded_coordinator(hass)
        try:
            if call.data.get("user_now"):
                coordinator.leave_untimed_now(call.data["device_id"])    # (#1424)
            coordinator.set_plan_override(
                call.data["device_id"], call.data["action"],
                call.data["minutes"], call.data.get("value"),
                user_now=bool(call.data.get("user_now", False)),
                fixed_end=bool(call.data.get("fixed_end", False)))
        except ValueError as err:
            # (#1523) the reason is the coordinator's own sentence; the
            # English text stays the message for a log or a script
            raise ServiceValidationError(
                str(err),
                translation_domain=DOMAIN,
                translation_key="plan_override_refused",
                translation_placeholders={"reason": str(err)},
            ) from err
        await coordinator.async_request_refresh()

    async def async_plan_override_clear_service(call: ServiceCall) -> None:
        """(#1085 Part B) End a device's override now."""
        coordinator = _loaded_coordinator(hass)
        coordinator.clear_plan_override(call.data["device_id"])
        await coordinator.async_request_refresh()

    try:
        from .coordinator.plan_override import ACTIONS as _PLAN_OVERRIDE_ACTIONS
        hass.services.async_register(
            DOMAIN, "plan_override", async_plan_override_service,
            schema=vol.Schema({
                vol.Required("device_id"): cv.string,
                vol.Required("action"): vol.In(_PLAN_OVERRIDE_ACTIONS),
                vol.Required("minutes"): vol.All(
                    vol.Coerce(int), vol.Range(min=1, max=24 * 60)),
                vol.Optional("value"): vol.Coerce(float),
                # (#1381 D31) the user's own Now: only this lifts Off
                vol.Optional("user_now"): cv.boolean,
                # (#1381 D30) the end is a clock time, not minutes from
                # the plug-in
                vol.Optional("fixed_end"): cv.boolean,
            }),
        )
        hass.services.async_register(
            DOMAIN, "plan_override_clear", async_plan_override_clear_service,
            schema=vol.Schema({vol.Required("device_id"): cv.string}),
        )
        _LOGGER.debug(
            "Registered services: %s.plan_override/plan_override_clear", DOMAIN)
    except Exception as err:  # noqa: BLE001
        _LOGGER.error("Failed to register the plan override services: %s", err)

    async def async_set_charger_departure(call: ServiceCall) -> None:
        """(#1023) The EV card's departure rows: each weekday's own time,
        one block, the top-up before leaving. Written like the charger's own
        entities write — no reload, so a click never tears down the
        coordinator (or a running boost) — and the plan's demand signature
        re-plans the night."""
        coordinator = _loaded_coordinator(hass)
        from .coordinator.departure import (
            LATE_CHARGE_KEY, WEEKDAY_KEY, WEEKDAYS, _hm,
        )
        cid = call.data["charger_id"]
        if coordinator._charger_cfg_by_id(cid) is None:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="charger_not_found",
                translation_placeholders={"charger": cid})
        writes: dict[str, Any] = {}
        if "by_weekday" in call.data:
            days = {}
            for day, value in (call.data["by_weekday"] or {}).items():
                if value is None or str(value).strip() == "":
                    continue    # an empty day leaves at the default
                hm = _hm(value)
                if day not in WEEKDAYS or hm is None:
                    raise ServiceValidationError(
                        translation_domain=DOMAIN,
                        translation_key="departure_bad_time",
                        translation_placeholders={
                            "day": str(day), "time": str(value)})
                days[day] = f"{hm[0]:02d}:{hm[1]:02d}"
            writes[WEEKDAY_KEY] = days
        if "one_block" in call.data:
            writes["ev_plan_one_block"] = bool(call.data["one_block"])
        if "late_charge_min" in call.data:
            writes[LATE_CHARGE_KEY] = int(call.data["late_charge_min"])
        for key, value in writes.items():
            persist_per_charger_option(
                hass, coordinator.config_entry, coordinator, cid, key, value)
        await coordinator.async_request_refresh()

    try:
        hass.services.async_register(
            DOMAIN, "set_charger_departure", async_set_charger_departure,
            schema=vol.Schema({
                vol.Required("charger_id"): cv.string,
                vol.Optional("by_weekday"): vol.Any(None, dict),
                vol.Optional("one_block"): cv.boolean,
                vol.Optional("late_charge_min"): vol.All(
                    vol.Coerce(int), vol.Range(min=0, max=120)),
            }),
        )
        _LOGGER.debug("Registered service: %s.set_charger_departure", DOMAIN)
    except Exception as err:  # noqa: BLE001
        _LOGGER.error("Failed to register set_charger_departure: %s", err)

    async def async_remove_leftovers_service(call: ServiceCall) -> None:
        """(#935) Delete what is the USER's, on their explicit say-so.

        SEM takes its own files on removal without asking. This service is the
        other half: the generated dashboard and the long-term statistics of
        SEM's entities are the user's history — a year of solar yield is not
        SEM's to throw away because it is being uninstalled — so they are only
        ever removed by someone choosing to remove them.

        Documented as "run this BEFORE removing SEM", because after removal
        there is no SEM left to run it.
        """
        coordinator = _loaded_coordinator(hass)
        from . import cleanup
        from .coordinator.repair_issues import clear_previous_install_leftovers

        # The schema has already coerced and defaulted these.
        want_stats = call.data["statistics"]
        want_dashboard = call.data["dashboard"]
        done = {"statistics": 0, "dashboard": False}

        if want_stats:
            # Scoped to THIS entry: a second SEM entry's history is not part
            # of this entry's leftovers (#935 review).
            _entry_id = str(getattr(
                getattr(coordinator, "config_entry", None), "entry_id", "") or "")
            ids = cleanup.sem_statistic_ids(hass, _entry_id or None)
            done["statistics"] = await cleanup.async_clear_statistics(hass, ids)
        if want_dashboard:
            # (#1428) every SEM dashboard (sem-dashboard, sem-next) and the
            # classic dashboard's saved copy — not only the retired one
            done["dashboard"] = bool(await cleanup.async_remove_dashboards(hass))

        clear_previous_install_leftovers(hass)
        _LOGGER.info(
            "#935 remove_leftovers: cleared %d statistic(s), dashboard %s",
            done["statistics"],
            "removed" if done["dashboard"] else "kept")

    try:
        # (#935) A SCHEMA, because the two fields are destructive and their
        # asymmetry is the safety: statistics default on, the dashboard off.
        # Registered bare, `dashboard: 12345` reached `bool(12345)` and the
        # off-by-default option armed itself — the rig's dashboard was
        # deleted by a junk value in a fault-injection call (13.09).
        hass.services.async_register(
            DOMAIN, "remove_leftovers", async_remove_leftovers_service,
            schema=vol.Schema({
                # A real boolean, not cv.boolean: that accepts any non-zero
                # NUMBER as yes (cv.boolean(12345) is True), and a truthy
                # number is not consent to an irreversible delete. Both of
                # these throw away history that cannot be got back, so they
                # take true or false and nothing else.
                vol.Optional("statistics", default=True): bool,
                vol.Optional("dashboard", default=False): bool,
            }))
        _LOGGER.debug("Registered service: %s.remove_leftovers", DOMAIN)
    except Exception as err:  # noqa: BLE001
        _LOGGER.error("Failed to register remove_leftovers service: %s", err)

    # Dashboard generation service
    async def async_generate_dashboard_service(call: ServiceCall) -> None:
        """Generate and install the SEM dashboard with all assets."""
        _loaded_coordinator(hass)   # the dashboard is made from a running SEM
        from .features.dashboard_generator import (
            NEXT_DASHBOARD_ICON, NEXT_DASHBOARD_PATH, NEXT_DASHBOARD_TITLE,
        )
        # (#1321) "classic" is a deprecated alias; the generator warns once.
        template = call.data.get("template", "next")
        dashboard_title = call.data.get("dashboard_title", "Solar Energy Management")
        dashboard_path = call.data.get("dashboard_path", "sem-dashboard")
        # With the default title/path the dashboard lands at /sem-next.
        if dashboard_path == "sem-dashboard":
            dashboard_path = NEXT_DASHBOARD_PATH
        if dashboard_title == "Solar Energy Management":
            dashboard_title = NEXT_DASHBOARD_TITLE
        dashboard_icon = NEXT_DASHBOARD_ICON
        # (#1321) a migration passes restart=False: it never restarts HA.
        allow_restart = call.data.get("restart", True)

        try:
            from .dashboard_generator import DashboardGenerator
            from homeassistant.helpers.storage import Store
            import shutil

            # Step 1: Install card JS files to /config/www/
            # All filesystem ops run in an executor to avoid blocking the event loop.
            #
            # (#784) A sem-system-diagram.svg used to be copied here too. It
            # was dead weight from the original import — no card, template or
            # doc ever referenced it in the repo's whole history, and the
            # diagram cards draw inline SVG. Already-installed copies under
            # /config/www/sem/ are left alone; _cleanup_stale_www only sweeps
            # sem-*.js from the www root, so nobody's custom card breaks.
            component_dir = os.path.dirname(__file__)
            card_src_dir = os.path.join(component_dir, "dashboard", "card")
            card_www_dir = os.path.join(
                hass.config.config_dir, "www",
                "custom_components", DOMAIN, "dashboard", "card",
            )

            # Top-level JS files we install as Lovelace resources. The
            # canonical card bundle is at dashboard/card/dist/sem-cards.js
            # (registered by _async_register_frontend_resources via its hashed
            # URL) — a top-level sem-cards.js is ALWAYS a stale rsync artifact
            # and would shadow the dist bundle by winning the
            # customElements.define race (#282 / user-reported regression
            # where the EV card kept reappearing on the Control tab after
            # being removed in code).
            CANONICAL_TOP_LEVEL = {
                "sem-localize.js",
            }
            def _install_assets() -> list[str]:
                """Sync top-level dashboard assets to /config/www/. Runs in executor."""
                # (#738) the per-language tables the loader lazily injects —
                # the mirror must carry them or the legacy /local channel 404s
                # (the #617 vendor/ class). Computed, not hardcoded: a new
                # language in translations.json rides along automatically.
                # Computed HERE rather than in the caller because os.listdir
                # is one of the calls HA's loop guard patches, and the caller
                # is a coroutine.
                canonical = CANONICAL_TOP_LEVEL | {
                    f for f in os.listdir(card_src_dir)
                    if f.startswith("sem-localize.") and f.endswith(".js")
                }
                os.makedirs(card_www_dir, exist_ok=True)
                cards: list[str] = []
                shadow_removed: list[str] = []
                if os.path.isdir(card_src_dir):
                    for fname in os.listdir(card_src_dir):
                        if not fname.endswith(".js"):
                            continue
                        # Hard whitelist: never install a top-level
                        # sem-cards.js (it shadows the dist bundle) or any
                        # other unrecognised top-level *.js that isn't part
                        # of the canonical set.
                        if fname not in canonical:
                            stale_target = os.path.join(card_www_dir, fname)
                            if os.path.exists(stale_target):
                                os.remove(stale_target)
                                shadow_removed.append(fname)
                            continue
                        shutil.copy2(
                            os.path.join(card_src_dir, fname),
                            os.path.join(card_www_dir, fname),
                        )
                        cards.append(fname)
                # Also nuke any pre-existing /config/www/ shadow of the
                # bundle from earlier bad installs — the dist bundle is the
                # only valid sem-cards.js.
                stale_top_cards = os.path.join(card_www_dir, "sem-cards.js")
                if os.path.exists(stale_top_cards):
                    os.remove(stale_top_cards)
                    shadow_removed.append("sem-cards.js (top-level shadow)")
                if shadow_removed:
                    _LOGGER.info(
                        "Removed %d shadow card file(s) from %s: %s",
                        len(shadow_removed), card_www_dir, shadow_removed,
                    )
                return cards

            installed_cards = await hass.async_add_executor_job(_install_assets)
            if installed_cards:
                _LOGGER.info("Installed %d card(s) to %s: %s", len(installed_cards), card_www_dir, installed_cards)

            # Step 1b: Clean up stale card copies in /config/www/ root
            # Old standalone installs may leave files that conflict with
            # the component-managed copies (double customElements.define).
            def _cleanup_stale_www() -> list[str]:
                www_dir = os.path.join(hass.config.config_dir, "www")
                removed = []
                for fname in os.listdir(www_dir) if os.path.isdir(www_dir) else []:
                    if fname.startswith("sem-") and fname.endswith(".js"):
                        stale = os.path.join(www_dir, fname)
                        os.remove(stale)
                        removed.append(fname)
                return removed

            stale_removed = await hass.async_add_executor_job(_cleanup_stale_www)
            if stale_removed:
                _LOGGER.info("Removed %d stale card(s) from /config/www/: %s", len(stale_removed), stale_removed)

            # Step 1c: Register cards as Lovelace resources (idempotent)
            # Compare by base URL (without ?v= query) to avoid duplicates
            # when _async_register_frontend_resources already added versioned URLs.
            # Also remove stale /local/sem-*.js entries (old standalone installs).
            resources_store: Store[dict[str, Any]]
            resources_store = Store(hass, 1, "lovelace_resources")
            resources_data = await resources_store.async_load() or {"items": []}
            if "items" not in resources_data:
                resources_data["items"] = []

            # Remove stale standalone resource entries (/local/sem-*.js) AND
            # any top-level sem-cards.js shadow (the canonical bundle is at
            # /dist/sem-cards.js — a top-level one is always a stale rsync
            # artifact and shadows the dist bundle by winning the
            # customElements.define race, leaving users with the OLD bundle
            # rendered even after a clean redeploy). See #282 regression.
            component_prefix = f"/local/custom_components/{DOMAIN}/"
            shadow_url = f"{component_prefix}dashboard/card/sem-cards.js"
            before_count = len(resources_data["items"])
            resources_data["items"] = [
                item for item in resources_data["items"]
                if not (
                    item.get("url", "").startswith("/local/sem-")
                    and component_prefix not in item.get("url", "")
                )
                and item.get("url", "").split("?")[0] != shadow_url
            ]
            stale_count = before_count - len(resources_data["items"])
            if stale_count:
                _LOGGER.info(
                    "Removed %d stale Lovelace resource(s) (incl. any sem-cards.js shadow)",
                    stale_count,
                )

            # Cache-busting: per-file content hash + manifest version (#301).
            # See _content_hash_cache_bust at module level.
            #
            # (#785) Every hash is read in ONE executor hop, before either
            # loop below asks for one. Calling a helper runs its body right
            # here on the event loop no matter which module the helper lives
            # in — HA's guard named __init__.py line 64 (the `open` inside
            # _content_hash_cache_bust) while this coroutine looked clean,
            # because the read was two calls away. Only handing work to an
            # executor moves it off the loop.
            manifest_path_l = os.path.join(component_dir, "manifest.json")

            # (#901) The per-language siblings are COPIED above (the loader
            # fetches them over /local) but never registered — so they are
            # absent from installed_bases too, and the orphan sweep below
            # removes any an older version left behind.
            registrable_cards = _registrable_card_files(installed_cards)
            installed_bases = {
                f"/local/custom_components/{DOMAIN}/dashboard/card/{fname}"
                for fname in registrable_cards
            }
            # The Lit bundle lives under dist/ so it never appears in the
            # root-level listdir above; whitelist it explicitly or the orphan
            # cleanup below would deregister it on every generate_dashboard call.
            installed_bases.add(
                f"/local/custom_components/{DOMAIN}/dashboard/card/dist/sem-cards.js"
            )
            existing_bases = {item.get("url", "").split("?")[0] for item in resources_data["items"]}
            # Both loops below bust exactly these: the files we install, plus
            # the SEM resources already registered that survive the orphan
            # sweep. Same filter as the sweep itself.
            bust_urls = set(installed_bases) | {
                base
                for base in existing_bases
                if f"/custom_components/{DOMAIN}/" in base and base.endswith(".js")
            }

            def _read_asset_versions() -> tuple[str, dict[str, str]]:
                """Runs in an executor — ``open`` is loop-guarded by HA."""
                try:
                    with open(manifest_path_l) as f:
                        version = json.load(f).get("version", "0")
                except Exception:
                    version = "0"
                return version, {
                    url: _content_hash_cache_bust(card_www_dir, url, version)
                    for url in bust_urls
                }

            _mver, _busts = await hass.async_add_executor_job(_read_asset_versions)

            def _cache_bust_for(base_url: str) -> str:
                # Bare version if a URL appeared after the hashes were read —
                # same fallback _content_hash_cache_bust uses for a bad read.
                return _busts.get(base_url, _mver)

            added_resources = []
            updated_resources = 0
            for fname in registrable_cards:
                base_url = f"/local/custom_components/{DOMAIN}/dashboard/card/{fname}"
                if base_url not in existing_bases:
                    import uuid as _uuid
                    resources_data["items"].append({
                        "id": _uuid.uuid4().hex,
                        "url": f"{base_url}?v={_cache_bust_for(base_url)}",
                        "type": "module",
                    })
                    added_resources.append(base_url)

            # Update ?v= on existing SEM resources and remove orphaned ones.
            # installed_bases is built above, with the cache-bust set.
            cleaned = []
            kept_items = []
            for item in resources_data["items"]:
                url = item.get("url", "")
                base = url.split("?")[0]
                if f"/custom_components/{DOMAIN}/" in base and base.endswith(".js"):
                    if base not in installed_bases:
                        # Card file no longer exists — remove orphaned resource
                        cleaned.append(base)
                        continue
                    new_url = f"{base}?v={_cache_bust_for(base)}"
                    if item["url"] != new_url:
                        item["url"] = new_url
                        updated_resources += 1
                kept_items.append(item)
            resources_data["items"] = kept_items
            if cleaned:
                _LOGGER.info("Removed %d orphaned card resource(s): %s", len(cleaned), cleaned)

            if added_resources or stale_count or updated_resources:
                await resources_store.async_save(resources_data)
                if added_resources:
                    _LOGGER.info("Registered %d new Lovelace resource(s): %s", len(added_resources), added_resources)
                if updated_resources:
                    _LOGGER.info("Updated cache-bust on %d Lovelace resource(s) (content-hash)", updated_resources)

            # Step 2: Generate dashboard config
            generator = DashboardGenerator(hass)
            dashboard_config = await generator.generate_dashboard(
                dashboard_title=dashboard_title,
                dashboard_path=dashboard_path,
                template=template,
            )

            if not dashboard_config:
                raise ValueError("Dashboard generator returned empty configuration")

            views = dashboard_config.get("views", [])
            if not views:
                raise ValueError("Dashboard config has no views")

            # Save dashboard to storage. Prefer HA's running LovelaceStorage
            # (writes storage AND updates the in-memory cache AND fires
            # `lovelace_updated`) so the regenerated dashboard reloads live —
            # no HA restart needed. Falls back to a direct Store write for the
            # first-install case, where HA hasn't registered the dashboard yet.
            storage_key = f"lovelace.{dashboard_path}"
            config_payload = {"views": views}
            reloaded_live = False
            try:
                ll_data = hass.data.get("lovelace")
                dashboards = getattr(ll_data, "dashboards", None)
                if dashboards is None and isinstance(ll_data, dict):
                    dashboards = ll_data.get("dashboards")
                live_dash = dashboards.get(dashboard_path) if isinstance(dashboards, dict) else None
                if live_dash is not None and hasattr(live_dash, "async_save"):
                    await live_dash.async_save(config_payload)
                    reloaded_live = True
                    _LOGGER.info(
                        "Dashboard '%s' regenerated and reloaded live (%d views, no restart needed)",
                        dashboard_path, len(views),
                    )
            except Exception as live_err:
                _LOGGER.warning(
                    "Live Lovelace reload failed, falling back to direct write: %s",
                    live_err,
                )

            if not reloaded_live:
                dashboard_store: Store[dict[str, Any]]
                dashboard_store = Store(hass, 1, storage_key)
                storage_data = {"config": config_payload}
                await dashboard_store.async_save(storage_data)
                _LOGGER.info(
                    "Dashboard config saved to .storage/%s with %d views "
                    "(restart HA to apply — first install or HA Lovelace API unavailable)",
                    storage_key, len(views),
                )

            # Register dashboard in lovelace_dashboards storage
            dashboards_store: Store[dict[str, Any]]
            dashboards_store = Store(hass, 1, "lovelace_dashboards")
            dashboards_data = await dashboards_store.async_load()
            if dashboards_data is None:
                dashboards_data = {"items": []}

            dashboard_exists = False
            for item in dashboards_data.get("items", []):
                if item.get("id") == dashboard_path:
                    item["mode"] = "storage"
                    item["title"] = dashboard_title
                    item["icon"] = dashboard_icon
                    item["show_in_sidebar"] = True
                    item["require_admin"] = False
                    dashboard_exists = True
                    break

            if not dashboard_exists:
                dashboards_data["items"].append({
                    "id": dashboard_path,
                    "mode": "storage",
                    "title": dashboard_title,
                    "icon": dashboard_icon,
                    "show_in_sidebar": True,
                    "require_admin": False,
                    "url_path": dashboard_path,
                })

            await dashboards_store.async_save(dashboards_data)

            # Restart only when the live-reload path didn't fire — that's the
            # first-install case where HA hasn't yet registered the dashboard
            # in its in-memory Lovelace registry, so the on-disk write alone
            # won't surface the new dashboard until next startup. When live-
            # reload succeeded (#257 / 1.5.15+), the in-memory cache and the
            # `lovelace_updated` event already pushed the new config to every
            # connected client — a browser hard-refresh is enough, and the
            # forced restart was both unnecessary and surprising (#282/UX).
            if reloaded_live:
                await hass.services.async_call(
                    "persistent_notification", "create",
                    {
                        "title": "SEM Dashboard Updated",
                        "message": (
                            f"Dashboard **{dashboard_title}** regenerated with {len(views)} views.\n\n"
                            f"Changes are live now — refresh the browser if cards look stale.\n\n"
                            f"Open it: [/{dashboard_path}](/{dashboard_path})"
                        ),
                        "notification_id": "sem_dashboard_success",
                    },
                )
                _LOGGER.info(
                    "Dashboard updated live: %s at /%s — no restart needed",
                    dashboard_title, dashboard_path,
                )
            elif allow_restart:
                await hass.services.async_call(
                    "persistent_notification", "create",
                    {
                        "title": "SEM Dashboard Created",
                        "message": (
                            f"Dashboard **{dashboard_title}** created with {len(views)} views.\n\n"
                            f"Address: /{dashboard_path}\n\n"
                            f"Home Assistant will restart in 5 seconds to apply the first install."
                        ),
                        "notification_id": "sem_dashboard_success",
                    },
                )
                _LOGGER.info(
                    "Dashboard created: %s at /%s — scheduling first-install restart",
                    dashboard_title, dashboard_path,
                )

                async def _delayed_restart(_now: datetime) -> None:
                    _LOGGER.info("Restarting Home Assistant to apply first-install dashboard")
                    await hass.services.async_call("homeassistant", "restart")

                from homeassistant.helpers.event import async_call_later
                async_call_later(hass, 5, _delayed_restart)
            else:
                # Saved and registered, but Lovelace has not loaded it yet.
                await hass.services.async_call(
                    "persistent_notification", "create",
                    {
                        "title": "SEM Dashboard Created",
                        "message": (
                            f"Dashboard **{dashboard_title}** is ready with {len(views)} views.\n\n"
                            f"It appears in the sidebar after the next Home Assistant restart. "
                            f"SEM does not restart it for you.\n\n"
                            f"Address: /{dashboard_path}"
                        ),
                        "notification_id": "sem_dashboard_success",
                    },
                )
                _LOGGER.info(
                    "Dashboard created: %s at /%s — visible after the next restart",
                    dashboard_title, dashboard_path,
                )

        except Exception as e:
            _LOGGER.error("Dashboard generation failed: %s", e, exc_info=True)
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="dashboard_generation_failed",
            ) from e

    try:
        hass.services.async_register(
            DOMAIN,
            "generate_dashboard",
            async_generate_dashboard_service,
            schema=vol.Schema({
                vol.Optional("dashboard_title", default="Solar Energy Management"): cv.string,
                vol.Optional("dashboard_path", default="sem-dashboard"): cv.string,
                vol.Optional("template", default="next"): vol.In(["classic", "next"]),  # "classic" = deprecated alias (#1321)
                vol.Optional("restart", default=True): cv.boolean,
            }),
        )
        _LOGGER.debug("Registered service: %s.generate_dashboard", DOMAIN)
    except Exception as err:
        _LOGGER.error("Failed to register generate_dashboard service: %s", err)

    # ── set_device_control_mapping service ──

    async def async_set_device_control_mapping(call: ServiceCall) -> None:
        """Manually map a control entity for an Energy Dashboard device."""
        coordinator = _loaded_coordinator(hass)
        registry = getattr(coordinator, '_device_registry', None)
        if not registry:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="device_registry_not_initialized",
            )

        energy_sensor = call.data.get("energy_sensor")
        control_entity = call.data.get("control_entity", "")
        control_type = call.data.get("control_type", "switch")
        service = call.data.get("service")
        # (#1419, #1443) A security device is never a load SEM may switch —
        # by entity, by service domain, or by an entity in the service data.
        _refuse_security_mapping(
            hass, control_entity=control_entity, control_type=control_type,
            service=service, param=call.data.get("param"),
            shed_value=call.data.get("shed_value"),
            restore_value=call.data.get("restore_value"))

        # Validate per control type: entity types need an entity; service needs a service.
        if control_type == "service":
            if not service:
                raise ServiceValidationError(
                    translation_domain=DOMAIN,
                    translation_key="mapping_service_required",
                )
        elif not control_entity:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="mapping_entity_required",
            )

        await registry.async_set_manual_mapping(
            energy_sensor,
            control_entity,
            control_type,
            service=service,
            param=call.data.get("param"),
            shed_value=call.data.get("shed_value"),
            restore_value=call.data.get("restore_value"),
        )
        _LOGGER.info(
            "Manual mapping set: %s → %s (%s)",
            energy_sensor, service if control_type == "service" else control_entity, control_type,
        )

    try:
        hass.services.async_register(
            DOMAIN,
            "set_device_control_mapping",
            async_set_device_control_mapping,
            schema=vol.Schema({
                vol.Required("energy_sensor"): cv.string,
                vol.Optional("control_entity", default=""): cv.string,
                vol.Optional("control_type", default="switch"): vol.In(
                    ["switch", "current", "service", "input_boolean"]
                ),
                vol.Optional("service"): cv.string,
                vol.Optional("param"): cv.string,
                vol.Optional("shed_value"): vol.Coerce(float),
                vol.Optional("restore_value"): vol.Coerce(float),
            }),
        )
        _LOGGER.debug("Registered service: %s.set_device_control_mapping", DOMAIN)
    except Exception as err:
        _LOGGER.error("Failed to register set_device_control_mapping service: %s", err)

    # ── remove_device_control_mapping service (#219) ──

    async def async_remove_device_control_mapping(call: ServiceCall) -> None:
        """Remove a manual mapping; device reverts to auto-discovery."""
        coordinator = _loaded_coordinator(hass)
        registry = getattr(coordinator, '_device_registry', None)
        if not registry:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="device_registry_not_initialized",
            )
        await registry.async_remove_manual_mapping(call.data.get("energy_sensor"))

    try:
        hass.services.async_register(
            DOMAIN,
            "remove_device_control_mapping",
            async_remove_device_control_mapping,
            schema=vol.Schema({
                vol.Required("energy_sensor"): cv.string,
            }),
        )
        _LOGGER.debug("Registered service: %s.remove_device_control_mapping", DOMAIN)
    except Exception as err:
        _LOGGER.error("Failed to register remove_device_control_mapping service: %s", err)

    # ── Drag-and-drop priority card services ──

    async def async_update_device_priorities(call: ServiceCall) -> None:
        """Batch update device priorities from drag-and-drop reorder."""
        coordinator = _loaded_coordinator(hass)
        priorities = call.data.get("priorities", [])

        # Update via unified registry if available
        registry = getattr(coordinator, '_device_registry', None)
        if registry:
            await registry.async_update_priority_overrides(priorities)
            _LOGGER.info("Updated priorities for %d devices via registry", len(priorities))
            return

        # (#913) only the fallback below touches the manager; the registry
        # fast-path above already returned for every normal install.
        _require_load_manager(coordinator)

        updated = 0
        for item in priorities:
            device_id = item.get("device_id")
            priority = item.get("priority")
            if device_id and priority is not None:
                await coordinator._load_manager.update_device_priority(device_id, int(priority))  # type: ignore[union-attr]  # _require_load_manager raised when there is none
                updated += 1
        _LOGGER.info("Updated priorities for %d devices via drag-and-drop", updated)

    try:
        hass.services.async_register(
            DOMAIN,
            "update_device_priorities",
            async_update_device_priorities,
            schema=vol.Schema({
                vol.Required("priorities"): list,
            }),
        )
        _LOGGER.debug("Registered service: %s.update_device_priorities", DOMAIN)
    except Exception as err:
        _LOGGER.error("Failed to register update_device_priorities service: %s", err)

    async def async_update_device_config(call: ServiceCall) -> None:
        """Update a single device property.

        (#913) No load-manager gate here. It used to sit above every
        branch, and 15 of the 18 properties this accepts — control mode,
        dependencies, every goal, the comfort band, the anti-cycle windows
        — go through the device registry and never touch the manager. With
        load management off (the default since #897) they were all refused
        with "not initialized — wait", for a manager that was never going
        to arrive. The three flag properties tolerate its absence below.
        """
        coordinator = _loaded_coordinator(hass)
        device_id: Any
        device_id = call.data.get("device_id")
        prop: Any
        prop = call.data.get("property")
        value = call.data.get("value")

        if prop in _DEVICE_FLAG_PROPERTIES:
            # (#650) Persist via the REGISTRY. Writing only into the
            # LoadManagement dict — as this did pre-fix — lost the flag on the
            # next `_sync_to_load_manager`, which replaces that entry wholesale
            # (drag / 35 s re-discovery / config change / restart). The registry
            # re-applies its overrides at device build, so the toggle sticks.
            # The LoadManagement write stays: it takes effect this cycle and it
            # is the ONLY store for devices the registry doesn't build
            # (per-charger `load_device_*` entries, service registrations).
            #
            # (#780) ``controllable`` / ``hands_off`` are the SAME toggle under
            # two names, and ``value`` keeps the card's polarity throughout:
            # True = "SEM may touch this load".
            # (#888) ``value`` arrives as cv.string, and ``bool("false")`` is
            # True — every falsey word a caller would naturally send ("false",
            # "0", "no", "off") turned into the opposite instruction. The
            # permission axis therefore had no way to be switched OFF through
            # the service even once its name was accepted.
            _flag = str(value).strip().lower() in ("true", "1", "on", "yes")
            # (#913) The registry write is the durable half (see the #650
            # note above); the manager write takes effect this cycle IF the
            # manager exists. With load management off it does not, and the
            # registry heals a later-enabled manager's row on its own sync
            # — so its absence is not a refusal. Only BOTH missing is.
            lm = getattr(coordinator, "_load_manager", None)
            reg = getattr(coordinator, "_device_registry", None)
            # (#1419) Refuse an unknown id BEFORE any write. The check used to
            # follow the manager write, so "not found" came back after the
            # flag had already been stored on a row nobody could see.
            _lm_rows = getattr(lm, "_devices", None) if lm is not None else None
            if ((reg is not None and not reg.knows_device(device_id))
                    or (reg is None and isinstance(_lm_rows, dict)
                        and device_id not in _lm_rows)):
                raise HomeAssistantError(
                    translation_domain=DOMAIN,
                    translation_key="device_not_found",
                    translation_placeholders={"device_id": device_id},
                )
            if lm is not None:
                if prop == "critical":
                    await lm.update_device_critical_status(device_id, _flag)
                else:
                    await lm.async_set_hands_off(device_id, not _flag)
            if reg is not None:
                await reg.async_set_device_flag(device_id, prop, _flag)
            elif lm is None:
                raise HomeAssistantError(
                    translation_domain=DOMAIN,
                    translation_key="device_registry_not_initialized",
                )
        elif prop == "control_mode":
            # Update device control mode: off / peak_only / surplus (#49)
            registry = getattr(coordinator, '_device_registry', None)
            if registry:
                # (#913 follow-up) same rule as the goals: an unknown id is
                # refused, not silently stored.
                if not registry.knows_device(device_id):
                    raise HomeAssistantError(
                        translation_domain=DOMAIN,
                        translation_key="device_not_found",
                        translation_placeholders={"device_id": device_id},
                    )
                await registry.update_device_control_mode(device_id, str(value))
                # (#1335) the mode is set; the load engine acts on it — now,
                # not one cycle later
                try:
                    await coordinator.async_request_refresh()
                except Exception:  # noqa: BLE001 — the next cycle acts anyway
                    _LOGGER.debug("Refresh after mode change failed", exc_info=True)
            else:
                raise HomeAssistantError(
                    translation_domain=DOMAIN,
                    translation_key="device_registry_not_initialized",
                )
        elif prop == "depends_on":
            # Update device dependency (#122). Persist via the REGISTRY so a
            # rebuild (drag / re-discovery / restart) re-applies it — pre-fix it
            # lived only on the transient device and got wiped ("separated all
            # the time"). #576.
            reg = getattr(coordinator, "_device_registry", None)
            device = coordinator._surplus_controller.get_device(device_id)
            if reg is not None and (device or value):
                await reg.async_set_dependency(device_id, [str(value)] if value else [])
                _LOGGER.info("Updated %s depends_on = %s", device_id,
                             [str(value)] if value else [])
            elif device:
                device.depends_on = [str(value)] if value else []
                _LOGGER.info("Updated %s depends_on = %s (no registry)", device_id,
                             device.depends_on)
            else:
                raise HomeAssistantError(
                    translation_domain=DOMAIN,
                    translation_key="device_not_found",
                    translation_placeholders={"device_id": device_id},
                )
        elif prop in _device_goal_properties():
            # (#559/#620) goal engine — persisted + applied live
            registry = getattr(coordinator, "_device_registry", None)
            if not registry:
                raise HomeAssistantError(
                    translation_domain=DOMAIN,
                    translation_key="device_registry_not_initialized",
                )
            # (#913 follow-up) a goal for a device this install does not
            # have is a silent no-op stored forever — say so instead.
            if not registry.knows_device(device_id):
                raise HomeAssistantError(
                    translation_domain=DOMAIN,
                    translation_key="device_not_found",
                    translation_placeholders={"device_id": device_id},
                )
            # (#1341) a charger is named in its setup and the battery row
            # has no name: a name stored for either would do nothing.
            if prop == "name" and not registry.can_be_named(device_id):
                raise ServiceValidationError(
                    translation_domain=DOMAIN,
                    translation_key="device_named_elsewhere",
                    translation_placeholders={"device_id": device_id},
                )
            # (#1020) a mode the device knows, or empty to clear; a Schedule
            # helper, or empty to clear. Anything else would store and then
            # silently be no schedule.
            if prop == "schedule_mode" and str(value) not in (
                "", "off", "peak_only", "surplus"
            ):
                raise ServiceValidationError(
                    translation_domain=DOMAIN,
                    translation_key="invalid_device_property",
                    translation_placeholders={"property": f"{prop}={value}"},
                )
            if prop == "schedule_entity" and str(value) and not str(
                value
            ).startswith("schedule."):
                raise ServiceValidationError(
                    translation_domain=DOMAIN,
                    translation_key="invalid_device_property",
                    translation_placeholders={"property": f"{prop}={value}"},
                )
            # (#1081) 2–3 points "°C:COP", or empty to clear. A curve that
            # cannot be read would be stored and then silently be no curve.
            if prop == "cop_curve":
                from .coordinator.heat_cost import (
                    format_cop_curve, parse_cop_curve)
                _curve = parse_cop_curve(value)
                if str(value).strip() and _curve is None:
                    raise ServiceValidationError(
                        translation_domain=DOMAIN,
                        translation_key="invalid_device_property",
                        translation_placeholders={"property": f"{prop}={value}"},
                    )
                value = format_cop_curve(_curve)
            if prop == "cop_source":
                from .coordinator.heat_cost import COP_SOURCES
                value = str(value or "").strip().lower()
                if value and value not in COP_SOURCES:
                    raise ServiceValidationError(
                        translation_domain=DOMAIN,
                        translation_key="invalid_device_property",
                        translation_placeholders={"property": f"{prop}={value}"},
                    )
            if prop == "top_up_policy" and str(value) not in (
                "solar_only", "cheap_hours"
            ):
                raise ServiceValidationError(
                    translation_domain=DOMAIN,
                    translation_key="invalid_device_property",
                    translation_placeholders={"property": f"{prop}={value}"},
                )
            # (#1048) L1 / L2 / L3 / 3ph / unknown — a typo must not place a
            # load on no phase at all
            if prop == "phase":
                from .consts.devices import is_load_phase
                if not is_load_phase(str(value)):
                    raise ServiceValidationError(
                        translation_domain=DOMAIN,
                        translation_key="invalid_device_property",
                        translation_placeholders={"property": f"{prop}={value}"},
                    )
            # (#620) normalize the two battery flags to a canonical bool string
            # so the stored dict + live apply agree regardless of "true"/"1"/"on".
            if prop in ("battery_assist_enabled", "battery_eligible_overnight",
                        "behind_operator_relay", "preheat"):
                value = str(str(value).strip().lower() in ("true", "1", "on", "yes"))
            # (#688) anti-cycle windows are non-negative minutes.
            if prop in ("min_on_time_min", "min_off_time_min"):
                try:
                    if float(value) < 0:  # type: ignore[arg-type]  # a None raises and is caught below
                        raise ValueError
                except (TypeError, ValueError) as err:
                    raise ServiceValidationError(
                        translation_domain=DOMAIN,
                        translation_key="invalid_device_property",
                        translation_placeholders={"property": f"{prop}={value}"},
                    ) from err
            # (#705) comfort temperatures are numbers; the offset is also
            # non-negative (a negative offset would silently widen the band).
            # Without this a value like "twenty-six" would store, then
            # _apply_goals' defensive parse would write 0.0 — disabling the
            # band with no error ever reaching the caller.
            if prop in ("comfort_target", "comfort_offset", "comfort_limit"):
                try:
                    _fv = float(value)  # type: ignore[arg-type]  # a None raises and is caught below
                    if prop == "comfort_offset" and _fv < 0:
                        raise ValueError
                except (TypeError, ValueError) as err:
                    raise ServiceValidationError(
                        translation_domain=DOMAIN,
                        translation_key="invalid_device_property",
                        translation_placeholders={"property": f"{prop}={value}"},
                    ) from err
            # (#812) a rate is a non-negative number (0 = none); a price
            # entity or a meter is a sensor / input_number, or empty.
            if prop == "tariff_rate":
                try:
                    _rv = float(value) if str(value).strip() else 0.0  # type: ignore[arg-type]  # a None raises and is caught below
                    if not math.isfinite(_rv) or _rv < 0:
                        raise ValueError
                except (TypeError, ValueError) as err:
                    raise ServiceValidationError(
                        translation_domain=DOMAIN,
                        translation_key="invalid_device_property",
                        translation_placeholders={"property": f"{prop}={value}"},
                    ) from err
                value = str(_rv)
            if prop in ("tariff_entity", "tariff_meter") and str(value) and not (
                str(value).startswith(("sensor.", "input_number."))
            ):
                raise ServiceValidationError(
                    translation_domain=DOMAIN,
                    translation_key="invalid_device_property",
                    translation_placeholders={"property": f"{prop}={value}"},
                )
            _tariff_before = None
            if prop in ("tariff_rate", "tariff_entity"):
                from .coordinator.device_tariff import tariff_of
                _live = coordinator._surplus_controller.get_device(device_id)
                _tariff_before = tariff_of(_live).configured if _live else None
            await registry.async_update_device_goal(device_id, prop, value)
            # (#812) The device's cost sensor exists only while it has its
            # own tariff: setting the first field or clearing the last one
            # reloads, so the sensor appears or goes.
            if _tariff_before is not None:
                _live = coordinator._surplus_controller.get_device(device_id)
                _entry = getattr(coordinator, "config_entry", None)
                if (_live is not None and _entry is not None
                        and tariff_of(_live).configured != _tariff_before):
                    hass.config_entries.async_schedule_reload(_entry.entry_id)
        else:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="invalid_device_property",
                translation_placeholders={"property": prop},
            )
        _LOGGER.info("Updated %s.%s = %s", device_id, prop, value)
        await coordinator.async_request_refresh()

    try:
        hass.services.async_register(
            DOMAIN,
            "update_device_config",
            async_update_device_config,
            schema=vol.Schema({
                vol.Required("device_id"): cv.string,
                # (#1586) the handler's own list: a name it knows is
                # never refused here
                vol.Required("property"): vol.In(list(device_config_properties())),
                vol.Required("value"): cv.string,
            }),
        )
        _LOGGER.debug("Registered service: %s.update_device_config", DOMAIN)
    except Exception as err:
        _LOGGER.error("Failed to register update_device_config service: %s", err)

    async def async_update_target_peak(call: ServiceCall) -> None:
        """Update target peak limit.

        (#913) Never refuses for a missing load manager. The limit is a
        config-entry option that the EV planner reads as its ceiling whether
        or not shedding is armed (``ev_control._get_peak_limit_w`` falls back
        to the option), so refusing to SET it while telling the user to
        enable load management prescribed the exact thing #897 exists to
        keep off. With a live manager the write goes through it (live
        re-plan); without one it takes the same ``set_option`` path the key
        already falls into today.
        """
        coordinator = _loaded_coordinator(hass)
        target: Any
        target = call.data.get("target_peak_limit")
        unlimited: Any
        unlimited = call.data.get("peak_limit_unlimited")
        lm: Any
        lm = getattr(coordinator, "_load_manager", None)
        if lm is not None:
            await lm.update_target_peak_limit(float(target), unlimited=unlimited)
            return
        # (#913, REFUTED once) The first version of this branch went through
        # ``set_option``, where ``target_peak_limit`` is UNROUTED — no number
        # entity, not a live key — and the unrouted path ends in a full
        # integration reload: a slider drag on every default install tore
        # down the coordinator managing the live inverter, battery and
        # charger, with a Modbus "stop forced charge" on the way out. A ruflo
        # reviewer caught it before PROD. ``persist_global_option`` is the
        # no-reload seam (#523/#547): it writes the option, updates
        # ``coordinator.config`` — which ``_get_peak_limit_w`` reads live — and
        # arms the skip so the update listener does not reload either.
        _entry = coordinator.config_entry
        persist_global_option(hass, _entry, coordinator,
                              "target_peak_limit", float(target))
        if unlimited is not None:
            persist_global_option(hass, _entry, coordinator,
                                  "peak_limit_unlimited", bool(unlimited))
        _LOGGER.info(
            "Updated target peak limit to %.1f kW%s", target,
            "" if unlimited is None else f" (unlimited={unlimited})",
        )

    try:
        hass.services.async_register(
            DOMAIN,
            "update_target_peak",
            async_update_target_peak,
            schema=vol.Schema({
                # (#717) Same range as the config flow. A hard-coded 20 kW
                # here silently rejected any service larger than a European
                # fuse box even once the form allowed it.
                vol.Required("target_peak_limit"): vol.All(
                    vol.Coerce(float),
                    vol.Range(min=MIN_PEAK_LIMIT_KW, max=MAX_PEAK_LIMIT_KW),
                ),
                # (#717 redesign) Optional: the Control-tab slider sends this
                # alongside the target in one atomic write when the drag
                # lands on the MAX notch. Omitted by callers that only ever
                # touch the numeric ceiling (e.g. an automation).
                vol.Optional("peak_limit_unlimited"): cv.boolean,
            }),
        )
        _LOGGER.debug("Registered service: %s.update_target_peak", DOMAIN)
    except Exception as err:
        _LOGGER.error("Failed to register update_target_peak service: %s", err)


async def _async_register_frontend_resources(hass: HomeAssistant) -> None:
    """Register frontend resources for the SEM dashboard cards."""
    try:
        import os

        component_path = os.path.dirname(__file__)
        dashboard_path = os.path.join(component_path, "dashboard")
        # Sentinel: the Lit bundle is the file that must exist for the cards to
        # load. The individual vanilla card files were removed once they were
        # migrated into dist/sem-cards.js (see _legacy_bases below); don't point
        # this guard at a per-card file or registration silently stops working.
        card_file_path = os.path.join(dashboard_path, "card", "dist", "sem-cards.js")

        if not os.path.exists(card_file_path):
            return

        static_path = f"/local/custom_components/{DOMAIN}/dashboard"

        # Serve the component's dashboard dir so the Lovelace resource URLs
        # below (the sem-cards.js bundle + sem-localize.js) actually resolve.
        # MUST be async_register_static_paths: the sync hass.http static-path
        # register did blocking I/O on the event loop and HA *removed* it in
        # 2025.7 (deprecated 2024.7). On 2025.7+ the old call raised
        # AttributeError, the bare ``except Exception: pass`` below swallowed it
        # as "already registered", the bundle URL went unserved, and EVERY sem-*
        # card rendered "Custom element doesn't exist" — the whole dashboard was
        # nothing but Konfigurationsfehler tiles (#799, reporter on HA 2026.8.2).
        try:
            # Imported inside this try (not above it) so a future symbol
            # rename surfaces at WARNING here rather than being swallowed at
            # debug by the outer handler — the class-48 shape this fix closes.
            from homeassistant.components.http import StaticPathConfig

            await hass.http.async_register_static_paths(
                [StaticPathConfig(static_path, dashboard_path, False)]
            )
        except (RuntimeError, ValueError) as err:
            # Benign: a reload re-runs setup and the path is already registered
            # from the previous load.
            _LOGGER.debug(
                "SEM static path already registered: %s (%s)", static_path, err
            )
        except Exception as err:  # noqa: BLE001
            # The #799 lesson: never silently swallow a static-path failure as
            # "already registered" — surface it. But a hiccup here must not
            # block the Lovelace-resource registration below.
            _LOGGER.warning("SEM static path registration failed: %s", err)

        # Register the JS as Lovelace resources (not add_extra_js_url) so they
        # load into HA's scoped custom-element registry. add_extra_js_url loads
        # as a plain <script> in the global scope, which conflicts with the
        # Lovelace resource load and leaves the element in the wrong registry —
        # symptom: "Custom element doesn't exist: sem-system-diagram-card".
        # Read version from manifest for cache-busting query param.
        # Without this, browsers cache the old JS indefinitely even with
        # cache_headers=False, because Lovelace resources are fetched once
        # and kept in the service worker cache.
        manifest_path = os.path.join(component_path, "manifest.json")
        card_dir = os.path.join(dashboard_path, "card")

        def _asset_versions() -> dict[str, Any]:
            """Per-asset cache-bust tokens: manifest version + short content hash.

            A plain rsync+restart deploy does NOT bump the manifest version, so a
            bare ``?v={version}`` stayed constant and browsers kept serving stale
            JS from the service-worker cache — notably a stale ``sem-localize.js``,
            which surfaced as stale dashboard translations on PROD (#240). Hashing
            the on-disk file makes ``?v=`` follow the actual content, busting the
            cache on any real change while staying stable across unrelated restarts.
            """
            import hashlib

            try:
                with open(manifest_path) as f:
                    base = json.load(f).get("version", "0")
            except Exception:
                base = "0"

            def _token(*rel_parts: str) -> Any:
                try:
                    with open(os.path.join(card_dir, *rel_parts), "rb") as f:
                        return f"{base}-{hashlib.sha1(f.read()).hexdigest()[:8]}"
                except OSError:
                    return base

            return {
                # (#738) hash the SOURCE, not the loader: the loader's bytes
                # don't move on a German-only change, but the German sibling
                # must still be cache-busted — the loader propagates this
                # token onto every injected sem-localize.<lang>.js URL.
                "localize": _token("..", "translations.json"),
                "bundle": _token("dist", "sem-cards.js"),
            }

        asset_v = await hass.async_add_executor_job(_asset_versions)
        # (#1381) the cards compare their own ?v= with this (sensor.sem_diag_version.card)
        hass.data[f"{DOMAIN}_card_version"] = asset_v['bundle']

        localize_base = f"{static_path}/card/sem-localize.js"
        # Single Lit bundle replaces all individual card JS files
        cards_bundle_base = f"{static_path}/card/dist/sem-cards.js"
        localize_url = f"{localize_base}?v={asset_v['localize']}"
        cards_bundle_url = f"{cards_bundle_base}?v={asset_v['bundle']}"

        # sem-localize.js is delivered as a Lovelace resource only
        # (registered below alongside the bundle and diagram card).
        # Cards constructed before the script finishes parsing wait
        # for the ``sem-localize-ready`` event dispatched at the end
        # of sem-localize.js — handled by every card's base class,
        # ``dashboard/card/src/base/sem-lit-base.js`` (#453, v1.7.3).
        # Earlier versions registered on a second channel via
        # ``add_extra_js_url`` to work around a perceived first-render
        # race; the ready-event mechanism in the base class makes
        # that unnecessary.

        # Legacy base URLs to clean up. Migrated to the single Lit
        # bundle. ``sem-localize.js`` is NOT in this list — it's
        # actively re-registered below as a Lovelace resource.
        _legacy_bases = [
            f"{static_path}/card/sem-shared.js",
            f"{static_path}/card/sem-reactive-base.js",
            f"{static_path}/card/sem-load-priority-card.js",
            # (#784) The standalone vanilla diagram card and the SEMBaseCard /
            # semReady layer it was the last consumer of. Both the standalone
            # and the bundle defined sem-system-diagram-card, and semDefineCard
            # is first-wins, so which implementation the user saw came down to
            # resource load order. 2.0 keeps only the bundled Lit version — the
            # one the dashboard actually renders. Listed here so upgrading
            # installs drop the now-404 resource instead of keeping it forever.
            f"{static_path}/card/sem-system-diagram-card.js",
            f"{static_path}/card/sem-period-selector-card.js",
            f"{static_path}/card/sem-chart-card.js",
            f"{static_path}/card/sem-solar-summary-card.js",
            f"{static_path}/card/sem-weather-card.js",
            f"{static_path}/card/sem-flow-card.js",
            f"{static_path}/card/sem-tab-header.js",
            f"{static_path}/card/sem-battery-card.js",
            f"{static_path}/card/sem-ev-status-card.js",
            f"{static_path}/card/sem-charger-status-card.js",
            f"{static_path}/card/sem-title-card.js",
            f"{static_path}/card/sem-dashboard-translator.js",
            f"{static_path}/card/sem-schedule-card.js",
            f"{static_path}/card/sem-solar-card.js",
            f"{static_path}/card/sem-costs-card.js",
            f"{static_path}/card/sem-grid-card.js",
            f"{static_path}/card/sem-control-card.js",
            f"{static_path}/card/sem-energy-impact-card.js",
            f"{static_path}/card/sem-battery-zones-card.js",
            f"{static_path}/card/sem-ev-progress-card.js",
            f"{static_path}/card/sem-costs-detail-card.js",
            f"{static_path}/card/sem-system-card.js",
            f"{static_path}/card/sem-home-status-card.js",
        ]

        try:
            resources = hass.data["lovelace"].resources
            if not resources.loaded:
                await resources.async_load()

            # YAML-mode Lovelace exposes a ``ResourceYAMLCollection`` whose
            # resource list is sourced from ``configuration.yaml`` and is
            # read-only — it doesn't implement ``async_create_item`` /
            # ``async_update_item`` / ``async_delete_item``. We can't
            # programmatically register the bundle there. Feature-detect via
            # the methods we'd need, and surface the URLs the user has to
            # add manually so the dashboard can actually load. Without this
            # branch the dashboard came up blank with only an unhelpful
            # warning in the log (#283 — Brkie, YAML-mode Lovelace).
            yaml_mode = not hasattr(resources, "async_create_item")
            if yaml_mode:
                _LOGGER.warning(
                    "SEM detected YAML-mode Lovelace; SEM card resources cannot be "
                    "registered automatically. Add the following to "
                    "configuration.yaml under `lovelace.resources` and restart:\n"
                    "  - url: %s\n    type: module\n"
                    "  - url: %s\n    type: module",
                    cards_bundle_url,
                    localize_url,
                )
                # (#799) …and SAY it where a user looks. The log line has
                # existed since #283; the reporter still met a dashboard of
                # Configuration Error cards and reinstalled twice before
                # finding it. A Repair carries the same URLs into Settings.
                _repair = yaml_mode_repair(True, [cards_bundle_url, localize_url])
                if _repair:
                    ir.async_create_issue(
                        hass, DOMAIN, "lovelace_yaml_mode",
                        is_fixable=False, is_persistent=True,
                        severity=ir.IssueSeverity.ERROR,
                        translation_key=_repair["translation_key"],
                        translation_placeholders=_repair["placeholders"],
                    )
                # Skip the rest of the registration block — none of the
                # mutating methods below are callable in YAML mode.
                raise _SEMYAMLModeSkip()
            # Storage mode: clear a stale repair from a previous YAML setup.
            ir.async_delete_issue(hass, DOMAIN, "lovelace_yaml_mode")

            # Build lookup: base URL (without query) → resource item
            existing_by_base = {}
            for item in resources.async_items():
                base = item["url"].split("?")[0]
                existing_by_base[base] = item

            # Remove legacy individual card resources (now bundled)
            for legacy_base in _legacy_bases:
                legacy_item = existing_by_base.get(legacy_base)
                if legacy_item:
                    await resources.async_delete_item(legacy_item["id"])
                    _LOGGER.info("Removed legacy SEM resource (now in Lit bundle): %s", legacy_base)

            # (#901) Sweep per-language localize siblings. They cannot be
            # named in _legacy_bases — the language set is whatever
            # translations.json holds — so they are matched by shape. An
            # install that never had them registered sees no delete at all,
            # which is why this reads the store instead of writing blindly.
            for sibling_base, sibling_item in existing_by_base.items():
                if not _is_localize_sibling(sibling_base):
                    continue
                await resources.async_delete_item(sibling_item["id"])
                _LOGGER.info(
                    "Removed per-language localize resource (the loader "
                    "injects it on demand since #738): %s", sibling_base
                )

            # Register single Lit bundle
            bundle_item = existing_by_base.get(cards_bundle_base)
            if bundle_item is None:
                await resources.async_create_item({"res_type": "module", "url": cards_bundle_url})
                _LOGGER.info("Registered SEM Lit bundle: %s", cards_bundle_url)
            elif bundle_item["url"] != cards_bundle_url:
                await resources.async_update_item(
                    bundle_item["id"], {"res_type": "module", "url": cards_bundle_url}
                )
                _LOGGER.info("Updated SEM Lit bundle: %s → %s", bundle_item["url"], cards_bundle_url)

            # (#784) The diagram card used to be registered here as a second,
            # standalone resource. It now ships inside the bundle like every
            # other card; the retired URL is cleaned up via _legacy_bases.

            # Register sem-localize.js as a Lovelace resource (single
            # delivery channel; see #453). Cards constructed before
            # this script parses listen for ``sem-localize-ready`` in
            # ``sem-lit-base.js`` and re-render once the global is
            # available.
            localize_item = existing_by_base.get(localize_base)
            if localize_item is None:
                await resources.async_create_item({"res_type": "module", "url": localize_url})
                _LOGGER.info("Registered SEM localize: %s", localize_url)
            elif localize_item["url"] != localize_url:
                await resources.async_update_item(
                    localize_item["id"], {"res_type": "module", "url": localize_url}
                )
                _LOGGER.info("Updated SEM localize: %s → %s", localize_item["url"], localize_url)
        except _SEMYAMLModeSkip:
            # Already logged the "manual config needed" warning above.
            pass
        except Exception as e:
            _LOGGER.warning("Could not register SEM Lovelace resources: %s", e)

    except Exception as e:
        _LOGGER.debug("Frontend resource registration skipped: %s", e)


async def _async_install_card_assets(
    hass: HomeAssistant, entry: ConfigEntry
) -> None:
    """Auto-install card JS files to /config/www/ on startup (#55).

    Only runs if the SEM dashboard was previously generated, detected by:
    1. Config entry flag `_install_dashboard_generated` (set by install flow)
    2. Dashboard storage file `.storage/lovelace.sem-dashboard` (set by service)

    On first install (no dashboard yet): skip — generate_dashboard handles it.
    On HACS update: auto-copy new/changed cards so restart is sufficient.
    Self-healing: recreates www dir if deleted but dashboard still exists.
    """
    import shutil

    component_dir = os.path.dirname(__file__)
    card_src_dir = os.path.join(component_dir, "dashboard", "card")
    card_www_dir = os.path.join(
        hass.config.config_dir, "www",
        "custom_components", DOMAIN, "dashboard", "card",
    )

    # Check if dashboard was ever generated
    dashboard_generated = False

    # Method 1: Config entry flag (set during install flow)
    if entry.options.get("_install_dashboard_generated"):
        dashboard_generated = True

    # Method 2: Dashboard storage file (set by generate_dashboard service)
    for _path in ("sem-dashboard", "sem-next"):
        if os.path.exists(os.path.join(
                hass.config.config_dir, ".storage", f"lovelace.{_path}")):
            dashboard_generated = True

    if not dashboard_generated:
        _LOGGER.debug(
            "SEM dashboard not yet generated — skipping card auto-install. "
            "Run the generate_dashboard service after setup."
        )
        return

    def _copy_cards() -> list[Any]:
        os.makedirs(card_www_dir, exist_ok=True)
        cards = []
        # Copy root-level JS files (sem-localize.js, etc.)
        if os.path.isdir(card_src_dir):
            for fname in os.listdir(card_src_dir):
                if fname.endswith(".js"):
                    src = os.path.join(card_src_dir, fname)
                    dst = os.path.join(card_www_dir, fname)
                    if not os.path.exists(dst) or os.path.getmtime(src) > os.path.getmtime(dst):
                        shutil.copy2(src, dst)
                        cards.append(fname)
        # Copy the Lit bundle from dist/ (#1321: the vendored Chart.js went
        # with the classic dashboard).
        for sub in ("dist",):
            sub_src_dir = os.path.join(card_src_dir, sub)
            sub_www_dir = os.path.join(card_www_dir, sub)
            if os.path.isdir(sub_src_dir):
                os.makedirs(sub_www_dir, exist_ok=True)
                for fname in os.listdir(sub_src_dir):
                    if fname.endswith(".js"):
                        src = os.path.join(sub_src_dir, fname)
                        dst = os.path.join(sub_www_dir, fname)
                        if not os.path.exists(dst) or os.path.getmtime(src) > os.path.getmtime(dst):
                            shutil.copy2(src, dst)
                            cards.append(f"{sub}/{fname}")
        # Also copy translations.json for sem-localize.js (#60)
        dashboard_dir = os.path.dirname(card_src_dir)
        translations_src = os.path.join(dashboard_dir, "translations.json")
        translations_dst = os.path.join(os.path.dirname(card_www_dir), "translations.json")
        if os.path.exists(translations_src):
            if not os.path.exists(translations_dst) or os.path.getmtime(translations_src) > os.path.getmtime(translations_dst):
                os.makedirs(os.path.dirname(translations_dst), exist_ok=True)
                shutil.copy2(translations_src, translations_dst)
                cards.append("translations.json")
        return cards

    updated = await hass.async_add_executor_job(_copy_cards)
    if updated:
        _LOGGER.info("Auto-installed %d updated card(s): %s", len(updated), updated)
    else:
        _LOGGER.debug("All card assets up to date")


async def _async_register_phase_services(hass: HomeAssistant) -> None:
    """Register the second block of SEM's actions (#1523: once, from
    ``async_setup``; each handler finds its entry when it is called)."""
    # Phase 0: Register/unregister surplus devices
    async def async_register_surplus_device(call: ServiceCall) -> Any | None:
        """Register a device for surplus control (#559 Phase 0).

        One call does everything: persisted across restarts, defaults to
        control_mode=surplus (that's what you register a device FOR;
        auto-discovered devices keep peak_only), and returns a summary.
        """
        coordinator = _loaded_coordinator(hass)
        # (#1419) A security device is never a load SEM may switch.
        from .features.load_device_discovery import is_security_entity
        if is_security_entity(hass, call.data.get("entity_id"), chosen=True):
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="security_device_not_a_load",
                translation_placeholders={"entity": str(call.data.get("entity_id"))},
            )
        spec = {
            "device_id": call.data.get("device_id"),
            "entity_id": call.data.get("entity_id"),
            "name": call.data.get("name") or call.data.get("device_id"),
            "priority": call.data.get("priority", 5),
            # (#744) No rating named means no rating — not 1 kW. The device
            # layer applies (and labels) the placeholder, so the first real
            # measurement can still replace it downward.
            "rated_power": call.data.get("rated_power"),
            "power_entity_id": call.data.get("power_entity_id"),
            # #600 — optional kWh energy counter; SEM autodetects a companion
            # power sensor on the device first, else derives power from this.
            "energy_entity_id": call.data.get("energy_entity_id"),
            # (#847) New devices start UNMANAGED — the user opts them in.
            # Same principle as #805's DEFAULT_DISCOVERED_CONTROL_MODE: on a
            # fresh install SEM must not adopt (and later actuate) loads
            # nobody handed it. hoyte's report: mode→Off on just-added
            # devices switched them OFF, because "surplus" was the silent
            # default and running loads were adopted under it.
            "control_mode": call.data.get("control_mode", "off"),
            "depends_on": call.data.get("depends_on") or [],
            # (#569) climate device support
            "device_type": call.data.get("device_type", "switch"),
            "hvac_mode": call.data.get("hvac_mode", "cool"),
            "target_temperature": call.data.get("target_temperature"),
        }
        # (#1586) the goal fields of this action's own schema, read from it:
        # a field the schema takes is never dropped here
        goal_fields = {
            k: call.data[k]
            for k in (str(field) for field in _register_goal_schema())
            if k in call.data
        }
        registry = getattr(coordinator, "_device_registry", None)
        if registry:
            if goal_fields:
                registry.seed_goals(spec["device_id"], goal_fields)
            summary = await registry.async_register_service_device(spec)
            if goal_fields:
                summary["goals"] = goal_fields
        else:
            # Registry not up (very early call) — register unpersisted so
            # the call still works; the user can re-run to persist.
            from .devices.base import surplus_device_from_spec, DeviceControlMode
            device = surplus_device_from_spec(hass, spec["device_id"], spec)
            try:
                device.control_mode = DeviceControlMode(spec["control_mode"])
            except ValueError:
                device.control_mode = DeviceControlMode.OFF  # (#847) creation default
            coordinator._surplus_controller.register_device(device)
            summary = {**spec, "persisted": False,
                       "total_devices": len(coordinator._surplus_controller._devices)}
        _LOGGER.info(
            "Registered surplus device: %s (priority %d, mode %s)",
            spec["name"], spec["priority"], spec["control_mode"],
        )
        if call.return_response:
            return summary
        return None

    hass.services.async_register(
        DOMAIN,
        "register_surplus_device",
        async_register_surplus_device,
        schema=vol.Schema({
            vol.Required("device_id"): cv.string,
            vol.Required("entity_id"): cv.string,
            vol.Optional("name"): cv.string,
            vol.Optional("priority", default=5): vol.All(int, vol.Range(min=1, max=10)),
            # (#744) NO default — a voluptuous default is always filled in, so
            # every call would arrive carrying 1 kW and the handler could never
            # see that the caller named no rating at all.
            vol.Optional("rated_power"): vol.Coerce(float),
            vol.Optional("power_entity_id"): cv.string,
            vol.Optional("energy_entity_id"): cv.string,  # #600
            # (#847) default "off" — devices are opted IN, never pre-owned
            vol.Optional("control_mode", default="off"): vol.In(
                ["off", "peak_only", "surplus"]
            ),
            vol.Optional("depends_on"): vol.All(cv.ensure_list, [cv.string]),
            # (#569) climate device support
            vol.Optional("device_type", default="switch"): vol.In(
                ["switch", "climate"]
            ),
            vol.Optional("hvac_mode", default="cool"): vol.In(
                # (#1323) by_forecast: SEM picks heat or cool from the
                # outdoor outlook ("auto" is the unit's own HA mode)
                list(CLIMATE_HVAC_MODES)
            ),
            vol.Optional("target_temperature"): vol.Coerce(float),
            # (#559) goal engine — grounded core (runtime target + policy)
            # the goal fields: one table for the schema and the handler
            **_register_goal_schema(),
        }),
        supports_response=SupportsResponse.OPTIONAL,
    )

    async def async_unregister_surplus_device(call: ServiceCall) -> dict[str, int | Any | None] | None:
        """Remove a service-registered surplus device (#559 Phase 0)."""
        coordinator = _loaded_coordinator(hass)
        device_id: Any
        device_id = call.data.get("device_id")
        registry = getattr(coordinator, "_device_registry", None)
        removed = False
        if registry:
            removed = await registry.async_unregister_service_device(device_id)
        elif coordinator._surplus_controller.get_device(device_id):
            coordinator._surplus_controller.unregister_device(device_id)
            removed = True
        if not removed:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="device_not_found",
                translation_placeholders={"device_id": device_id},
            )
        _LOGGER.info("Unregistered surplus device: %s", device_id)
        if call.return_response:
            return {
                "device_id": device_id,
                "removed": True,
                "total_devices": len(coordinator._surplus_controller._devices),
            }
        return None

    hass.services.async_register(
        DOMAIN,
        "unregister_surplus_device",
        async_unregister_surplus_device,
        schema=vol.Schema({
            vol.Required("device_id"): cv.string,
        }),
        supports_response=SupportsResponse.OPTIONAL,
    )

    _LOGGER.debug(
        "Phase services registered: register_surplus_device, "
        "unregister_surplus_device"
    )

    # #442: in-dashboard option writes. The Configuration tab card
    # writes one key at a time via this service rather than walking the
    # OptionsFlow programmatically — the OptionsFlow has 7 steps and
    # would require the card to know which step owns each key, which is
    # the very coupling the dashboard tab is meant to avoid. The HA
    # public ``config_entries/update`` WebSocket call rejects the
    # ``options`` field (it's reserved for the OptionsFlow round-trip),
    # so this service is the supported escape hatch.
    async def async_set_option(call: ServiceCall) -> None:
        """Write one or more keys into the SEM ConfigEntry options.

        Two behaviors based on key kind (#462/#464 fix):

        * **Structural keys** (entity wiring — heat pump relays, hot
          water entity, ev_chargers list shape): force an integration
          reload so controllers get re-instantiated against the new
          wiring. This preserves the #448 heat-pump-relay fix that
          motivated the v1.7.2-beta.2 always-reload behavior.

        * **Tunable keys** (everything else — modes, thresholds,
          targets, switches): mirror the new value into
          ``coordinator.config`` in place and suppress the listener's
          reload via ``_skip_options_reload``. Matches the per-charger
          ``select.py`` / ``number.py`` runtime-tweak pattern that
          existed in v1.7.1 and earlier. Avoids destroying + recreating
          the coordinator (with all attendant per-charger / split-grid
          state) on every tunable change.

        Plus: when ``ev_chargers`` is in the payload, **merge by id**
        instead of full-replace so a partial submit from the Config
        card can never drop a sibling charger (#464 cross-talk).
        """
        options = call.data.get("options")
        if not isinstance(options, dict):
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="set_option_invalid_payload",
            )
        # (#1528) a setting that is gone is refused, and nothing is stored:
        # SEM would not read it, so a "done" would not be true
        from .going_away import removed_settings
        _removed = removed_settings()
        _rows = options.get("ev_chargers")
        _gone = sorted({k for k in options if k in _removed} | {
            k for row in (_rows if isinstance(_rows, list) else [])
            if isinstance(row, dict) for k in row if k in _removed})
        if _gone:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="set_option_setting_gone",
                translation_placeholders={"keys": ", ".join(_gone)},
            )
        # Identify the SEM entry (single-instance integration).
        sem_entries = hass.config_entries.async_entries(DOMAIN)
        if not sem_entries:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="set_option_no_entry",
            )
        target_entry = sem_entries[0]
        if len(sem_entries) > 1:
            for e in sem_entries:
                if e.entry_id == call.data.get("entry_id"):
                    target_entry = e
                    break

        # Smart-merge ``ev_chargers`` by id (#464) — see
        # ``_merge_ev_chargers_by_id`` for the contract.
        #
        # Fall back to ``entry.data.ev_chargers`` when entry.options
        # doesn't have the key — same foot-gun as the per-charger
        # select / number setters in #469. A fresh install has its
        # chargers in entry.data only; the smart-merge needs to see
        # them so a partial submit doesn't append a stray ghost entry
        # and lose the existing chargers on next reload. Caught by
        # ``test_set_option_ev_chargers_partial_submit_preserves_sibling``
        # in the test_services_real.py framework tests.
        if isinstance(options.get("ev_chargers"), list):
            # (#1386) a charger's name is typed on the dashboard: one line,
            # at most 60 characters, like a load's (#1341)
            from .features.device_registry import clean_load_name
            options = {**options, "ev_chargers": [
                {**c, "name": clean_load_name(c["name"])}
                if isinstance(c, dict) and "name" in c else c
                for c in options["ev_chargers"]]}
            existing_list = (
                (target_entry.options or cast("dict[str, Any]", {})).get("ev_chargers")
                or (target_entry.data or cast("dict[str, Any]", {})).get("ev_chargers")
                or []
            )
            # (#1381 S11) "now" is the user's own Now, and it has an end:
            # started here through the same one function the select and the
            # voice intents use. It is NOT stored as the untimed always_max
            # (that is the old name's "until full" and stays what it was).
            _now_ids: list[str] = []
            _end_ids: list[str] = []
            _incoming = []
            for _c in options["ev_chargers"]:
                if (isinstance(_c, dict) and _c.get("id")
                        and str(_c.get("charge_mode") or "") == "now"):
                    _now_ids.append(str(_c["id"]))
                    _c = {k: v for k, v in _c.items() if k != "charge_mode"}
                    # (#1424) a timed Now from the untimed one ("until
                    # full", stored always_max) gives the strategy back, in
                    # THIS write, so the merge below cannot put it back.
                    _was = next((e for e in existing_list if isinstance(e, dict)
                                 and str(e.get("id")) == str(_c["id"])), None)
                    if _was and str(_was.get("charge_mode") or "") == "always_max":
                        from .consts.ev_charge_modes import battery_help_of, strategy_for
                        _c = {**_c, "charge_mode": strategy_for(
                            "sun_tariff", battery_help_of(_was))}
                elif (isinstance(_c, dict) and _c.get("id")
                        and isinstance(_c.get("charge_mode"), str)):
                    _end_ids.append(str(_c["id"]))     # any other mode ends a timed Now
                _incoming.append(_c)
            options = {
                **options,
                "ev_chargers": _merge_ev_chargers_by_id(
                    existing_list, _incoming),
            }
            # (#1412) a phase switch value its number cannot take
            _refused = _phase_values_refusal(
                hass, existing_list, options["ev_chargers"])
            if _refused:
                raise ServiceValidationError(
                    translation_domain=DOMAIN,
                    translation_key="phase_switch_value_out_of_range",
                    translation_placeholders={"reason": _refused},
                )
            # started once the charger payload has passed its own checks
            if _now_ids:
                _coord: Any
                _coord = getattr(target_entry, "runtime_data", None)
                if _coord is None or not hasattr(_coord, "start_user_now"):
                    raise ServiceValidationError(
                        translation_domain=DOMAIN,
                        translation_key="entry_not_loaded",
                    )
                for _cid in _now_ids:
                    # the strategy was handed back in this same write above
                    _coord.start_user_now(_cid, hand_back=False)
            # (#1424) the same rule as the mode select: a mode other than Now
            # ends a running timed Now, so "until full" is not masked by it
            _coord2 = getattr(target_entry, "runtime_data", None)
            if _end_ids and _coord2 is not None and hasattr(_coord2, "clear_plan_override"):
                _po2 = getattr(_coord2, "_plan_overrides", None) or {}
                for _cid in _end_ids:
                    _rec = _po2.get(_cid)
                    if _rec is not None and getattr(_rec, "action", "") == "force":
                        _coord2.clear_plan_override(_cid)

        # (#1204) The Config card sends one battery's edit of a per-battery
        # list, by its place in the battery order the card read. It goes to
        # that battery's slot today, and every other slot stays as saved: a
        # whole list from the card's copy put the old order back after the
        # batteries changed, and emptied the others after a failed read.
        from .coordinator.battery_controls import battery_slot_edits
        try:
            options = battery_slot_edits(options, {
                **(target_entry.data or cast("dict[str, Any]", {})), **(target_entry.options or cast("dict[str, Any]", {}))})
        except LookupError:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="battery_list_changed",
            ) from None
        except ValueError:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="set_option_invalid_payload",
            ) from None

        # (#1077) The card picks a value preset the way the options flow
        # does: the preset fills the fields it owns, and a hand-changed one
        # of those makes it "custom". These keys are read when the tariff
        # provider is built, so they take the reload path below.
        from .tariff.value_layer import (
            VALUE_OPTION_KEYS, apply_value_preset, basis_contradiction,
        )
        if any(k in options for k in VALUE_OPTION_KEYS):
            _stored = {**(target_entry.data or cast("dict[str, Any]", {})), **(target_entry.options or cast("dict[str, Any]", {}))}
            options = apply_value_preset(options, _stored)
            # (#1077) An all-in price adds nothing: refuse a markup, tax or
            # VAT beside it, judged on the merged result. Zeroing one is
            # always allowed.
            if basis_contradiction({**_stored, **options}, options):
                raise ServiceValidationError(
                    translation_domain=DOMAIN,
                    translation_key="value_needs_spot_basis",
                )

        merged = {**(target_entry.options or cast("dict[str, Any]", {})), **options}
        if merged == (target_entry.options or {}):
            _LOGGER.debug(
                "set_option no-op (values unchanged): %s",
                list(options.keys()),
            )
            return

        # Split keys: structural (reload required) vs tunable (route
        # through the matching ``number`` / ``switch`` / ``select``
        # entity so the entity's own write path runs — that's the
        # path that updates ``_attr_native_value`` + writes state,
        # and it already snapshots ``_skip_options_reload`` so the
        # listener short-circuits. Routing through the entity is the
        # only way to avoid the cached-``_attr_native_value`` bug
        # caught live on HA-TEST: setting a tunable directly via
        # ``async_update_entry`` updates the persisted options but
        # leaves the displayed entity stale until the next reload.
        structural_keys = [
            k for k in options if k in _SET_OPTION_STRUCTURAL_KEYS
        ]
        tunable_keys = [
            k for k in options if k not in _SET_OPTION_STRUCTURAL_KEYS
        ]

        # Route each tunable through its per-entity write path FIRST
        # (#485 G4): the direct entry write below triggers a reload,
        # and routing entities while that reload tears them down made
        # mixed payloads drop tunable values mid-loop. Each entity's
        # write path updates entity state, persists to entry.options,
        # and snapshots _skip_options_reload — so no reload, AND
        # entity state is fresh. Unrecognized keys fall through to
        # the direct write.
        # (#637) Keys that the runtime re-reads from coordinator.config every
        # cycle (hw/hp refresh block, the notifier) — route via
        # persist_global_option: in-place config update + _refresh_runtime_
        # config + snapshot, NO reload. Keys consumed only at construction
        # (tariff_mode, battery scheduler params) deliberately stay on the
        # reload path — live-applying them would be the #462 lie.
        _SET_OPTION_LIVE_CONFIG_KEYS = {
            "hot_water_minimum_temperature", "hot_water_legionella_target",
            "heat_pump_max_setpoint",
            "mobile_notification_service",
            # (#819) The coordinator re-applies this to the forecast
            # reader every cycle (set_preferred_source), so it is a
            # genuinely live key rather than a construction-time one.
            "solar_forecast_source",
            # (#829) The coordinator reads this fresh from config on every
            # daily-rollover check (retention_is_due), so changing it takes
            # effect without a reload — a genuinely live key.
            "status_retention_days",
            # (#1088) read fresh every cycle by _grid_co2_reading
            "grid_co2_entity", "co2_live_intensity",
            # (#1090) read every cycle by _export_value_threshold
            "export_value_threshold",
        }
        # (#637) Some options are backed by number entities under a DIFFERENT
        # name (number.py CONFIG_KEY_MAP, #542) — the naive number.sem_<key>
        # check missed them (the legionella dual-path confusion). Reverse-map
        # option key → entity suffix so they entity-route like any other.
        from .number import CONFIG_KEY_MAP as _NUM_MAP, NUMBER_TYPES as _NUM_TYPES
        from .coordinator.install_modules import (
            entity_kept as _entity_kept, presence_of as _presence_of,
        )
        _OPTION_TO_ENTITY = {v: k for k, v in _NUM_MAP.items()}
        _NUMBER_KEYS = {d.key for d in _NUM_TYPES}

        # (#636) Load-management peaks have LIVE updaters but no number
        # entities — pre-fix they fell to the unrouted → entry-write →
        # RELOAD path, so a card slider change never reached the running
        # planner mid-session (the #462 silent-no-op class, caught live
        # when a mid-charge peak change didn't step the EV night rate).
        _LM_LIVE_KEYS = {
            "target_peak_limit": "update_target_peak_limit",
            "warning_peak_level": "update_warning_peak_level",
            "emergency_peak_level": "update_emergency_peak_level",
        }
        # (#1055 follow-up) The grid levels are written live as numbers
        # below. Refuse one that is not a number before anything is written.
        for _k in _LM_LIVE_KEYS:
            if _k in tunable_keys:
                try:
                    _ok = math.isfinite(float(options[_k]))
                except (TypeError, ValueError):
                    _ok = False
                if not _ok:
                    raise ServiceValidationError(
                        translation_domain=DOMAIN,
                        translation_key="set_option_invalid_payload",
                    )

        unrouted: list[str] = []
        for key in tunable_keys:
            value = options[key]
            _coord = getattr(target_entry, "runtime_data", None)
            _lm = getattr(_coord, "_load_manager", None) if _coord is not None else None
            if key in _LM_LIVE_KEYS and _lm:
                await getattr(_lm, _LM_LIVE_KEYS[key])(float(value))
                continue
            # (#1055 follow-up) The grid limit and its "no limit" flag are
            # settings the EV sizing and the published sensor read live
            # (``_target_peak_limit_kw`` / ``_peak_limit_unlimited``), with
            # or without a load manager. Without one, these keys fell to the
            # unrouted path and every Config-tab save reloaded the whole
            # integration — the reload #913 took out of the Control slider.
            # Same writes as ``update_target_peak``.
            if key == "peak_limit_unlimited" and _lm:
                _target: Any
                _target = options.get("target_peak_limit",
                                      _coord._target_peak_limit_kw())
                await _lm.update_target_peak_limit(
                    float(_target), unlimited=_coerce_switch_on(value))
                continue
            if (key in _LM_LIVE_KEYS or key == "peak_limit_unlimited") and _coord is not None:
                persist_global_option(
                    hass, target_entry, _coord, key,
                    _coerce_switch_on(value) if key == "peak_limit_unlimited"
                    else float(value))
                continue
            if key in _SET_OPTION_LIVE_CONFIG_KEYS:
                _c2 = getattr(target_entry, "runtime_data", None)
                if _c2 is not None:
                    persist_global_option(hass, target_entry, _c2, key, value)
                    continue
            _ent_suffix = _OPTION_TO_ENTITY.get(key, key)
            # (#996) A tunable whose number entity this house does not get
            # (its capability is absent) has nothing to refresh and nothing
            # built from it: store it without a reload (the #462 rule), so
            # it is in place if the capability appears.
            if (_coord is not None and _ent_suffix in _NUMBER_KEYS
                    and not _entity_kept("number", _ent_suffix, _presence_of(_coord))):
                persist_global_option(hass, target_entry, _coord, key, value)
                continue
            if hass.states.get(f"number.sem_{_ent_suffix}") is not None:
                await hass.services.async_call(
                    "number", "set_value",
                    {"entity_id": f"number.sem_{_ent_suffix}", "value": value},
                    blocking=True,
                )
                continue
            if hass.states.get(f"number.sem_{key}") is not None:
                await hass.services.async_call(
                    "number", "set_value",
                    {"entity_id": f"number.sem_{key}", "value": value},
                    blocking=True,
                )
            elif hass.states.get(f"switch.sem_{key}") is not None:
                svc = "turn_on" if _coerce_switch_on(value) else "turn_off"
                await hass.services.async_call(
                    "switch", svc,
                    {"entity_id": f"switch.sem_{key}"},
                    blocking=True,
                )
            elif hass.states.get(f"select.sem_{key}") is not None:
                # (#1039) the option the select lists, never its label
                await hass.services.async_call(
                    "select", "select_option",
                    {"entity_id": f"select.sem_{key}",
                     "option": listed_option(
                         hass, f"select.sem_{key}", str(value))},
                    blocking=True,
                )
            else:
                unrouted.append(key)

        # ONE direct entry write for everything that didn't go through
        # an entity (structural wiring + unrouted keys), then ONE
        # reload. Unrouted keys reload too (#485 G1): keys like
        # ``tariff_mode`` or the ``battery_*`` scheduler params are
        # consumed at coordinator construction only — the previous
        # mirror into ``coordinator.config`` looked successful in
        # diagnostics while the constructed provider/scheduler kept
        # the old value until the next restart (the #462 silent-no-op
        # class). The skip snapshot is armed so the update listener
        # doesn't schedule a SECOND reload racing the explicit one.
        direct_keys = structural_keys + unrouted
        if direct_keys:
            direct_merged = {
                **(target_entry.options or cast("dict[str, Any]", {})),
                **{k: options[k] for k in direct_keys},
            }
            if direct_merged != (target_entry.options or {}):
                coordinator = getattr(target_entry, "runtime_data", None)
                if coordinator is not None:
                    coordinator._skip_options_reload = dict(direct_merged)
                hass.config_entries.async_update_entry(
                    target_entry, options=direct_merged,
                )
                await hass.config_entries.async_reload(target_entry.entry_id)

        # #605 — INFO, not debug: these lines ARE the config change history.
        # The Config tab's Diagnose panel surfaces recent SEM log lines, so a
        # user who fat-fingered a value can see exactly which keys changed and
        # when (values included; the bulky ev_chargers list is elided).
        _LOGGER.info(
            "set_option wrote %d key(s) to entry %s: %s "
            "(structural=%s reload=%s)",
            len(options), target_entry.entry_id,
            {k: options[k] for k in list(options)[:8] if k != "ev_chargers"},
            structural_keys, bool(direct_keys),
        )

    hass.services.async_register(
        DOMAIN,
        "set_option",
        async_set_option,
        schema=vol.Schema({
            vol.Required("options"): dict,
            vol.Optional("entry_id"): cv.string,
        }),
    )

    # #528 Phase 4 — remove an EV charger from the dashboard. ``set_option``
    # smart-merges ``ev_chargers`` (additive, keeps siblings — #464), so it
    # can't express a removal. This service drops the charger by id and
    # reloads. Explicit-intent + id-keyed so it can never accidentally clobber
    # a sibling the way a full-list replace could.
    async def async_remove_charger(call: ServiceCall) -> None:
        charger_id = (call.data.get("charger_id") or "").strip()
        # (#1523) no entry and no such charger are said, not passed over
        target_entry = _sem_entry(hass)
        sem_entries = hass.config_entries.async_entries(DOMAIN)
        if len(sem_entries) > 1 and call.data.get("entry_id"):
            for e in sem_entries:
                if e.entry_id == call.data["entry_id"]:
                    target_entry = e
                    break
        existing = (
            (target_entry.options or cast("dict[str, Any]", {})).get("ev_chargers")
            or (target_entry.data or cast("dict[str, Any]", {})).get("ev_chargers")
            or []
        )
        dicts = [c for c in existing if isinstance(c, dict)]
        kept = [c for c in dicts if c.get("id") != charger_id]
        if not charger_id or len(kept) == len(dicts):
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="charger_not_found",
                translation_placeholders={"charger": charger_id},
            )
        # (#1054 follow-up) A charger lives in TWO stores: ``entry.data``
        # (what setup wrote) and ``entry.options`` (what the user changed).
        # Removing it from options alone let the start-up heal put it back
        # from data on the next reload — weindler's "Healed ev_chargers
        # options list: stored ids [] -> healed ids ['goecharger_…']". A
        # remove removes it everywhere it lives.
        new_data_list, _ = chargers_without(
            (target_entry.data or cast("dict[str, Any]", {})).get("ev_chargers"), None, charger_id)
        new_options = {**(target_entry.options or cast("dict[str, Any]", {})), "ev_chargers": kept}
        coordinator = getattr(target_entry, "runtime_data", None)
        update: dict[str, Any] = {"options": new_options}
        if new_data_list is not (target_entry.data or cast("dict[str, Any]", {})).get("ev_chargers"):
            update["data"] = {**(target_entry.data or cast("dict[str, Any]", {})), "ev_chargers": new_data_list}
        # (#1154) The first charger's flat keys go with it: the next charger
        # becomes first and would read its power and set its current.
        if dicts and dicts[0].get("id") == charger_id:
            _flat = _drop_flat_wiring_of_a_removed_first(
                hass, target_entry, kept,
                data=update.get("data", target_entry.data),
                options=new_options, why=f"Removed charger '{charger_id}'")
            if _flat is not None:
                update = _flat
                new_options = _flat["options"]
        if coordinator is not None:
            coordinator._skip_options_reload = dict(new_options)
        hass.config_entries.async_update_entry(target_entry, **update)
        await hass.config_entries.async_reload(target_entry.entry_id)
        _LOGGER.info("Removed EV charger '%s' (%d remain)", charger_id, len(kept))

    hass.services.async_register(
        DOMAIN,
        "remove_charger",
        async_remove_charger,
        schema=vol.Schema({
            vol.Required("charger_id"): cv.string,
            vol.Optional("entry_id"): cv.string,
        }),
    )

    # #442: Configuration-tab read-back service. HA's public
    # ``config_entries/get`` WS call strips ``data`` and ``options``
    # for security, so the dashboard has no way to display current
    # values for option-only fields (entity pickers, slot toggles,
    # etc.). This service returns the merged config dict the
    # OptionsFlow uses internally.
    async def async_get_config(call: ServiceCall) -> dict[str, Any]:
        """Return the merged ``data + options`` for the SEM entry.

        Uses ``supports_response=ONLY`` so the frontend can call this
        via ``hass.callService('solar_energy_management', 'get_config',
        {}, undefined, undefined, true)`` and receive the dict in the
        response.
        """
        target = _sem_entry(hass)      # (#1523) no entry is an error
        sem_entries = hass.config_entries.async_entries(DOMAIN)
        requested = call.data.get("entry_id") if call.data else None
        if requested and len(sem_entries) > 1:
            for e in sem_entries:
                if e.entry_id == requested:
                    target = e
                    break
        merged = {**(target.data or cast("dict[str, Any]", {})), **(target.options or cast("dict[str, Any]", {}))}
        # (#1421) beside the config, never in it: the card picks a new
        # charger's id outside these, and a save does not write them back
        from .unit_ids import CHARGERS, used_unit_ids
        return {"config": merged, "entry_id": target.entry_id,
                "charger_ids_used": sorted(used_unit_ids(target, CHARGERS))}

    hass.services.async_register(
        DOMAIN,
        "get_config",
        async_get_config,
        schema=vol.Schema({
            vol.Optional("entry_id"): cv.string,
        }),
        supports_response=SupportsResponse.ONLY,
    )

    async def async_export_session_history(call: ServiceCall) -> dict[str, Any]:
        """(#1024) The stored charging sessions as rows and as CSV text.

        For automations and scripts that keep their own log. The card
        builds its own download from the same rows over the websocket
        command; this is the path with no browser in it.
        """
        from .session_history import (
            charger_names, history_for, select_sessions, sessions_csv,
        )
        data: dict[str, Any]
        data = call.data or cast("dict[str, Any]", {})
        # (#1523) "no sessions" is an answer only from a running SEM
        _loaded_entry(hass, data.get("entry_id"))
        history = history_for(hass, data.get("entry_id")) or []
        rows = select_sessions(history, charger_id=data.get("charger_id"),
                               since=data.get("since"))
        # (#1410) the charger column is the name the user gave it
        names = charger_names(hass, data.get("entry_id"))
        return {"rows": rows, "csv": sessions_csv(rows, names)}

    hass.services.async_register(
        DOMAIN,
        "export_session_history",
        async_export_session_history,
        schema=vol.Schema({
            vol.Optional("entry_id"): cv.string,
            vol.Optional("charger_id"): cv.string,
            vol.Optional("since"): cv.string,
        }),
        supports_response=SupportsResponse.ONLY,
    )

    # #476 item 5 escape hatch: sign-detection locks now PERSIST across
    # restarts, so a wrongly-learned lock no longer clears itself on
    # reboot. This service forgets grid + battery sign locks (RAM and
    # storage) and re-arms the warmup so the signs re-learn cleanly.
    async def async_reset_sign_detection(call: ServiceCall) -> None:
        """Reset persisted sign-detection state on the SEM entry."""
        requested = call.data.get("entry_id") if call.data else None
        # #588 L1 — ANY entry_id given must match, never a silent fall
        # through to the first entry. (#1523) No entry, a wrong id and an
        # entry that is not running are errors the caller reads.
        target = _loaded_entry(hass, requested)
        coordinator = target.runtime_data
        reader = getattr(coordinator, "_sensor_reader", None)
        if reader is not None:
            reader.reset_sign_state()
        # (#690) A reverted auto-correction latches the balance self-heal off so
        # it can't oscillate. This service IS the manual retry, so clear it.
        coordinator._sign_flip_latched = False
        coordinator._sign_flip_attempted = False
        coordinator._negative_balance_count = 0
        coordinator._positive_balance_count = 0
        storage = getattr(coordinator, "_storage", None)
        if storage is not None:
            storage.set_sign_state({})
            # (#1208) the record beside it, too
            basis = reader.export_battery_basis() if reader is not None else None
            if isinstance(basis, dict):
                storage.set_battery_sign_basis(basis)
            # (#1209) Now, not queued: the queued save lands only once the
            # cycles stop, so a restart before it read the old signs back.
            await storage.async_save_energy_now()
        # A re-learn must start clean: drop any prior one-tap user flip
        # (#461 / #588) so the freshly-learned sign isn't silently re-inverted
        # on top. Only touches the entry — and reloads — when a flip was
        # actually set, so the common reset path stays reload-free.
        opts: Mapping[str, Any]
        opts = target.options or cast("dict[str, Any]", {})
        grid_flip = bool(opts.get("grid_sign_user_flip", False))
        batt_flip = bool(opts.get("battery_sign_user_flip", False)  # #588 H3
                         or opts.get(BATTERY_FLIP_SENSORS_KEY))  # (#1375)
        if grid_flip or batt_flip:
            cleared: dict[str, Any]
            cleared = {**opts, "grid_sign_user_flip": False, "battery_sign_user_flip": False,
                       BATTERY_FLIP_SENSORS_KEY: [],
                       "grid_sign_user_flip_source": None}   # (#971) the binding goes with it
            cleared.pop("grid_sign_user_flip_on_fixed", None)   # (#1294) and its mark
            if coordinator is not None:
                coordinator._skip_options_reload = dict(cleared)
            hass.config_entries.async_update_entry(target, options=cleared)
            await hass.config_entries.async_reload(target.entry_id)
        _LOGGER.info("reset_sign_detection: cleared sign locks on entry %s", target.entry_id)

    hass.services.async_register(
        DOMAIN,
        "reset_sign_detection",
        async_reset_sign_detection,
        schema=vol.Schema({
            vol.Optional("entry_id"): cv.string,
        }),
    )

    # #461 one-tap sign flip + support payload. When the auto-detect or a
    # genuinely undecidable meter (swapped / net-only counters) lands the
    # wrong import/export convention, the user taps the Control-tab button:
    # this toggles the persisted ``grid_sign_user_flip`` option (which sits
    # on TOP of the auto/manual decision in sensor_reader), reloads so the
    # corrected sign takes effect immediately, and returns a diagnostics
    # dict the button copies into a pre-filled GitHub issue. The captured
    # payload is what lets us improve the autodetect for that meter class.
    def _save_signs(coordinator: Any, reader: Any) -> None:
        """(#1525) What a tap changed goes into the store before the reload:
        the unload saves the last cycle's state, and a flip that was over
        would be over again."""
        storage = getattr(coordinator, "_storage", None)
        state = reader.export_sign_state()
        if storage is not None and isinstance(state, dict):
            storage.set_sign_state(state)

    async def async_flip_grid_sign(call: ServiceCall) -> dict[str, Any]:
        """Flip the grid-power sign and return a #461 support payload."""
        requested = call.data.get("entry_id") if call.data else None
        # #588 L1 — an entry_id given must match. (#1523) No entry and a
        # wrong id are errors, not an answer with ``ok: false``.
        target = _sem_entry(hass, requested)
        coordinator = getattr(target, "runtime_data", None)
        # Snapshot diagnostics BEFORE the flip — captures the state the
        # user is reporting as wrong (raw meter value, counters, evidence).
        diag = {}
        reader = getattr(coordinator, "_sensor_reader", None) if coordinator else None
        if reader is not None:
            try:
                diag = reader.grid_sign_diagnostics()
            except Exception:  # noqa: BLE001 — diag must never block the flip
                _LOGGER.debug("flip_grid_sign: diagnostics snapshot failed", exc_info=True)

        current = bool((target.options or cast("dict[str, Any]", {})).get("grid_sign_user_flip", False))
        # (#1192) A saved flip about another meter (#971) is off for this one:
        # the tap flips this meter, as the log line asks, instead of only
        # clearing the old flip. A second tap with no meter turns it off.
        if current and reader is not None:
            current = reader.user_flip_on_for_tap()
        new_flip = not current
        # (#971) the tap is bound to the grid source it corrects; the reader
        # knows which branch read the meter this cycle.
        if reader is not None:
            new_options = reader.user_flip_options(target.options or {}, new_flip)
            _save_signs(coordinator, reader)
        else:
            # (#1192) no reader, no meter read: bound to none, never to the
            # next meter found
            new_options = {**(target.options or cast("dict[str, Any]", {})), "grid_sign_user_flip": new_flip,
                           "grid_sign_user_flip_source": (
                               NO_GRID_SOURCE if new_flip else None)}
            new_options.pop("grid_sign_user_flip_on_fixed", None)   # (#1294)
        # Suppress the update-listener reload; we issue one explicit reload
        # so the new sign is live without a double tear-down (set_option
        # pattern).
        if coordinator is not None:
            coordinator._skip_options_reload = dict(new_options)
        hass.config_entries.async_update_entry(target, options=new_options)
        await hass.config_entries.async_reload(target.entry_id)
        _LOGGER.info(
            "flip_grid_sign: user_flip %s -> %s on entry %s",
            current, new_flip, target.entry_id,
        )
        diag["user_flip_now"] = new_flip
        return {"ok": True, "user_flip": new_flip, "diagnostics": diag}

    hass.services.async_register(
        DOMAIN,
        "flip_grid_sign",
        async_flip_grid_sign,
        schema=vol.Schema({
            vol.Optional("entry_id"): cv.string,
        }),
        supports_response=SupportsResponse.OPTIONAL,
    )

    # #588 B1 — battery sign flip, mirrors async_flip_grid_sign exactly.
    # When the battery charge/discharge appears inverted and the auto-detect
    # or brand seed locked the wrong sign, the user taps "Fix battery sign"
    # on the Config tab: this toggles the persisted ``battery_sign_user_flip``
    # option, reloads so the corrected sign takes effect immediately, and
    # returns a diagnostics dict for a GitHub issue.
    async def async_flip_battery_sign(call: ServiceCall) -> dict[str, dict[str, Any] | bool | Any | None]:
        """Flip the battery-power sign and return a #588 support payload."""
        requested = call.data.get("entry_id") if call.data else None
        # #588 L1 — entry_id must match exactly. (#1523) No entry and a
        # wrong id are errors, not an answer with ``ok: false``.
        target = _sem_entry(hass, requested)
        coordinator = getattr(target, "runtime_data", None)
        # Snapshot diagnostics BEFORE the flip — captures the state the
        # user is reporting as wrong (raw battery value, counters, evidence).
        diag = {}
        reader = getattr(coordinator, "_sensor_reader", None) if coordinator else None
        if reader is not None:
            try:
                diag = reader.battery_sign_diagnostics()
            except Exception:  # noqa: BLE001 — diag must never block the flip
                _LOGGER.debug("flip_battery_sign: diagnostics snapshot failed", exc_info=True)

        opts = dict(target.options or {})
        # (#1375) several batteries: the tap names ONE of them. A two-sensor
        # battery is never turned over: its direction is declared.
        ed = getattr(reader, "_energy_dashboard_config", None)
        from .ha_energy_reader import battery_units
        combined = list(getattr(ed, "battery_power_list", None) or [])
        several = ed is not None and len(battery_units(ed)) >= 2
        named = (call.data or cast("dict[str, Any]", {})).get("battery")
        flips = list(opts.get(BATTERY_FLIP_SENSORS_KEY) or [])
        # (#1525) a flip made for a sensor that has another name now is off
        # for the one read here: the tap turns it on
        still = getattr(reader, "_flips_named_for", None)
        if callable(still):
            flips = [e for e in flips if e not in combined or e in still(flips)]
        if several:
            if named not in combined:
                # (#1523) refused as an error that lists the batteries
                _listed = ", ".join(
                    f"{e} (flipped)" if e in flips else e for e in combined)
                if named:
                    raise ServiceValidationError(
                        translation_domain=DOMAIN,
                        translation_key="battery_flip_not_possible",
                        translation_placeholders={
                            "battery": str(named), "batteries": _listed},
                    )
                raise ServiceValidationError(
                    translation_domain=DOMAIN,
                    translation_key="battery_flip_name_one",
                    translation_placeholders={"batteries": _listed},
                )
            new_flip = named not in flips
            flips = [e for e in flips if e != named] + ([named] if new_flip else [])
            # the old one-for-all flag names no battery on a home of several
            new_options = {**opts, BATTERY_FLIP_SENSORS_KEY: flips,
                           "battery_sign_user_flip": False}
        elif len(combined) == 1 and combined[0] in flips:
            # (#1375) the one battery left was named on a home of several:
            # the tap turns that flip off, not on again
            new_flip = False
            new_options = {**opts, "battery_sign_user_flip": False,
                           BATTERY_FLIP_SENSORS_KEY: [
                               e for e in flips if e != combined[0]]}
        else:
            new_flip = not bool(opts.get("battery_sign_user_flip", False))
            new_options = {**opts, "battery_sign_user_flip": new_flip}
        # (#1525) set anew, or off: what it was set on is noted again
        forget = getattr(reader, "forget_flip", None)
        if callable(forget):
            forget(f"battery:{named}" if several else "battery")
            _save_signs(coordinator, reader)
        # Suppress the update-listener reload; one explicit reload issued below.
        if coordinator is not None:
            coordinator._skip_options_reload = dict(new_options)
        hass.config_entries.async_update_entry(target, options=new_options)
        await hass.config_entries.async_reload(target.entry_id)
        _LOGGER.info(
            "flip_battery_sign: user_flip %s on entry %s (battery %s)",
            new_flip, target.entry_id, named or "the one battery",
        )
        diag["user_flip_now"] = new_flip
        return {"ok": True, "user_flip": new_flip, "battery": named,
                "diagnostics": diag}

    hass.services.async_register(
        DOMAIN,
        "flip_battery_sign",
        async_flip_battery_sign,
        schema=vol.Schema({
            vol.Optional("entry_id"): cv.string,
            vol.Optional("battery"): cv.string,   # (#1375) the battery's power sensor
        }),
        supports_response=SupportsResponse.OPTIONAL,
    )

    # #432: per-section Diagnose payload. The Configuration tab's
    # ``<sem-diagnose-button>`` Lit element calls this service with a
    # ``section`` name, gets back a focused JSON slice + recent log
    # lines, then shows it in a modal with a "Copy to clipboard"
    # button. The user pastes the result on the discussion → maintainer
    # gets a signal-rich payload instead of the 5 MB diagnostics dump.
    #
    # Phase 1 (this beta): supports ``all`` + ``heat_pump`` cleanly.
    # Other sections return a generic slice for now; their dedicated
    # slicers land in a follow-up beta. The button shell + modal +
    # copy flow are wired everywhere so the user surface is consistent.
    # Per-section diagnose slicers. Each section's tuple is
    # ``(state_keys, option_keys_or_prefix_predicate)``. State keys are
    # SEM-published ``coordinator.data`` keys. Option key predicates
    # are either an explicit set or a callable that selects keys from
    # ``merged_cfg``. Heat-pump uses the explicit-set form because it
    # has a small, stable surface; other sections use predicates so
    # they pick up per-charger entries inside ``ev_chargers`` lists.
    _DIAGNOSE_HEAT_PUMP_STATE = {
        "heat_pump_registered", "heat_pump_registration_status",
        "heat_pump_mode", "heat_pump_sg_ready_state", "heat_pump_solar_boost",
        "heat_pump_relay1_entity", "heat_pump_relay2_entity",
        "heat_pump_climate_entity",
        "heat_pump_relay1_state", "heat_pump_relay2_state",
        "heat_pump_climate_state",
        # v1.7.2-beta.2: #421 audit's runtime path recorders, now
        # surfaced through coordinator.data so users can see WHY the
        # heat pump did/didn't activate on the last cycle.
        "heat_pump_activation_path", "heat_pump_deactivation_path",
        "heat_pump_relay_path", "heat_pump_temperature_reading_path",
        "heat_pump_offpeak_path", "heat_pump_current_temperature",
        "heat_pump_cop", "heat_pump_cost_of_heat",
    }
    _DIAGNOSE_HEAT_PUMP_OPTION = {
        "heat_pump_relay1_entity", "heat_pump_relay2_entity",
        "heat_pump_climate_entity", "heat_pump_boost_offset",
        "heat_pump_max_setpoint", "heat_pump_priority", "heat_pump_cop",
        "heat_pump_power_sensor", "heat_pump_temperature_sensor",
        "heat_pump_rated_power", "heat_pump_force_on_threshold",
        "heat_pump_sg_ready_service", "heat_pump_sg_ready_service_data",
        "heat_pump_sg_ready_state_entity", "heat_pumps",
        "heat_pump_relay1_on_value", "heat_pump_relay1_off_value",
        "heat_pump_relay2_on_value", "heat_pump_relay2_off_value",
    }
    # Hot water — config visibility (controller not currently wired
    # into the production path; v1.7.2-beta.2 surfaces config so
    # support can verify settings, and reserves the state keys for
    # when the controller is hooked up).
    _DIAGNOSE_HOT_WATER_OPTION = {
        "hot_water_entity", "hot_water_temperature_sensor",
        "hot_water_solar_target",
        "hot_water_legionella_target", "hot_water_minimum_temperature",
        "hot_water_priority", "hot_water_rated_power",
    }
    _DIAGNOSE_HOT_WATER_STATE = {
        # v1.7.2-beta.6 (#454): wire-up complete. HotWaterController
        # is now registered with the SurplusController when
        # ``hot_water_entity`` is set, so the runtime state surface
        # populates these keys.
        "hot_water_registered", "hot_water_entity",
        "hot_water_temperature_sensor",
        "hot_water_current_temperature",
        "hot_water_solar_target",
        "hot_water_legionella_target", "hot_water_hours_since_legionella",
        "hot_water_legionella_cycle_active",
        "hot_water_activation_path", "hot_water_deactivation_path",
        "hot_water_temperature_safety_path",
        "hot_water_temperature_reading_path",
        "hot_water_legionella_path",
    }
    # EV chargers — fleet aggregates + per-charger nested entries
    _DIAGNOSE_EV_OPTION_TOP = {
        "ev_chargers",  # whole list — most useful for diagnose
        "ev_min_current", "ev_max_current", "ev_phases", "ev_voltage",
        "daily_ev_target", "daily_ev_target_max",
        "ev_target_type", "ev_target_soc", "ev_target_soc_max",
        "ev_battery_capacity_kwh", "ev_kwh_per_100km",
        "ev_enable_delay_seconds", "ev_disable_delay_seconds",
    }
    _DIAGNOSE_EV_STATE_PREFIXES = ("ev_", "charger_", "daily_ev", "session_")
    # Tariff — pricing config + classifier diagnostics
    _DIAGNOSE_TARIFF_OPTION = {
        "tariff_mode", "tariff_classification_mode", "tariff_schedule_entity",
        "dynamic_tariff_entity", "dynamic_forecast_entity", "dynamic_feedin_entity",
        "electricity_import_rate", "electricity_off_peak_rate",
        "electricity_export_rate", "demand_charge_rate",
        "grid_import_surcharge",
        "cheap_price_threshold", "expensive_price_threshold",
        # (#1077) what a kWh is worth
        "tariff_value_preset", "import_price_basis", "import_markup",
        "import_energy_tax", "import_vat_percent", "feed_in_fee_model",
        "feed_in_fee", "feed_in_fee_tiers",
        "export_value_threshold",   # (#1090)
    }
    _DIAGNOSE_TARIFF_STATE = {
        "tariff_provider", "tariff_is_dynamic", "tariff_currency",
        "tariff_price_level", "tariff_classifier_path",
        "tariff_current_import_rate", "tariff_current_export_rate",
        # (#1077) where the tiered feed-in fee stands
        "tariff_export_ytd_kwh", "tariff_feed_in_fee_rate",
        "tariff_next_fee_tier_kwh",
        "tariff_today_min_price", "tariff_today_max_price", "tariff_today_avg_price",
        "tariff_next_cheap_start", "tariff_next_cheap_end",
        "tariff_upcoming", "tariff_schedule_today",
        "tariff_rate_steps",   # (#1390)
        # v1.7.2-beta.3: classifier visibility for the "all day cheap"
        # class of misclassifications. ``tariff_today_prices_count``
        # of 0 means SEM isn't seeing per-hour data — JS card will
        # fall back to mirroring the current price level for the chart.
        # ``tariff_parsed_interval_seconds`` exposes 15-min vs hourly
        # detection so we can spot a NL Tibber Pulse / ENTSO-E shape
        # mismatch (RienduPre, Discussion #432).
        "tariff_today_prices_count", "tariff_today_level_counts",
        "tariff_today_first_price", "tariff_today_last_price",
        "tariff_parsed_attribute", "tariff_parsed_count",
        "tariff_parsed_interval_seconds",
    }
    # Battery zones
    _DIAGNOSE_BATTERY_ZONES_OPTION = {
        "battery_priority_soc", "battery_buffer_soc", "battery_auto_start_soc",
        "battery_capacity_kwh",
    }
    _DIAGNOSE_BATTERY_ZONES_STATE = {
        "battery_soc", "battery_power", "battery_charge_power",
        "battery_discharge_power", "battery_status",
        "battery_health_score", "battery_temperature",
    }
    # Battery scheduler
    _DIAGNOSE_BATTERY_SCHEDULER_OPTION = {
        "battery_charge_scheduler_enabled", "battery_capacity_kwh",
        "battery_max_charge_power_w", "battery_roundtrip_efficiency",
        "battery_cycle_cost", "battery_precharge_trigger_hour",
        "battery_max_target_soc", "battery_min_deficit_kwh",
        "battery_pessimism_weight", "battery_force_charge_negative_price",
        "battery_replan_interval_min", "battery_prefer_consecutive_window",
    }
    _DIAGNOSE_BATTERY_SCHEDULER_STATE = {
        "battery_scheduler_active", "battery_scheduler_target_soc",
        "battery_scheduler_target_kwh", "battery_scheduler_window_start",
        "battery_scheduler_window_end", "battery_scheduler_reason",
    }
    # Load management
    _DIAGNOSE_LOAD_MGMT_OPTION = {
        "load_management_enabled", "target_peak_limit",
        "peak_limit_unlimited",
        "warning_peak_level", "emergency_peak_level",
    }
    _DIAGNOSE_LOAD_MGMT_STATE = {
        "load_management_status", "load_management_recommendation",
        "loads_currently_shed", "controllable_devices_count",
        "consecutive_peak_15min", "monthly_consecutive_peak",
        "current_vs_peak_percentage", "available_load_reduction",
        # (#433, #896) why: the state machine's paths and the shed verdict
        "state_decision_path", "process_path", "action_path", "last_error",
        "shed_path", "shed_need_w", "shed_sheddable_w", "shed_futile",
        "uncontrolled_w",
    }
    # Forecast
    _DIAGNOSE_FORECAST_OPTION = {
        "forecast_dampening_factor",  # the one config knob that exists
    }
    _DIAGNOSE_FORECAST_STATE = {
        "forecast_today_kwh", "forecast_tomorrow_kwh",
        "forecast_source", "forecast_available",
        "forecast_dampening_factor", "forecast_remaining_today_kwh",
        "best_surplus_window",
    }
    # Notifications
    _DIAGNOSE_NOTIFICATIONS_OPTION = {
        "enable_charger_notifications", "enable_mobile_notifications",
        "mobile_notification_service",
    }
    _DIAGNOSE_NOTIFICATIONS_STATE: set[str]
    _DIAGNOSE_NOTIFICATIONS_STATE = set()  # notifications are fire-and-forget; no state surface
    # Advanced
    _DIAGNOSE_ADVANCED_OPTION = {
        "observer_mode", "update_interval", "minimum_solar_power",
    }
    _DIAGNOSE_ADVANCED_STATE = {
        "observer_mode", "update_interval", "minimum_solar_power",
        # ``last_update`` still lives in coordinator.data (this reads from there,
        # not entity attributes). ``delta_triggered`` was never populated and is
        # gone as of #581 — dropped here too rather than leave a dead key.
        "last_update",
    }

    _DIAGNOSE_SLICERS = {
        "heat_pump": (_DIAGNOSE_HEAT_PUMP_OPTION, _DIAGNOSE_HEAT_PUMP_STATE),
        "hot_water": (_DIAGNOSE_HOT_WATER_OPTION, _DIAGNOSE_HOT_WATER_STATE),
        "ev_chargers": (_DIAGNOSE_EV_OPTION_TOP, _DIAGNOSE_EV_STATE_PREFIXES),
        "tariff": (_DIAGNOSE_TARIFF_OPTION, _DIAGNOSE_TARIFF_STATE),
        "battery_zones": (_DIAGNOSE_BATTERY_ZONES_OPTION, _DIAGNOSE_BATTERY_ZONES_STATE),
        "battery_scheduler": (_DIAGNOSE_BATTERY_SCHEDULER_OPTION, _DIAGNOSE_BATTERY_SCHEDULER_STATE),
        "load_management": (_DIAGNOSE_LOAD_MGMT_OPTION, _DIAGNOSE_LOAD_MGMT_STATE),
        "forecast": (_DIAGNOSE_FORECAST_OPTION, _DIAGNOSE_FORECAST_STATE),
        "notifications": (_DIAGNOSE_NOTIFICATIONS_OPTION, _DIAGNOSE_NOTIFICATIONS_STATE),
        "advanced": (_DIAGNOSE_ADVANCED_OPTION, _DIAGNOSE_ADVANCED_STATE),
    }

    _DIAGNOSE_LOG_NEEDLES = {
        "all": (),  # no filter — caller wants every recent SEM line
        "heat_pump": ("heat_pump", "heatpump", "sg_ready", "HeatPumpController"),
        "hot_water": ("hot_water", "hot water", "HotWaterController", "boiler", "dhw"),
        "ev_chargers": ("ev_control", "ev_charger", "keba", "wallbox", "charger_"),
        "battery_zones": ("battery_soc", "zone", "battery_priority"),
        "tariff": ("tariff", "classifier", "percentile", "nordpool", "tibber"),
        "battery_scheduler": ("battery_charge_scheduler", "precharge"),
        "load_management": ("load_management", "peak_management"),
        "forecast": ("forecast",),
        "notifications": ("notification", "notify"),
        "advanced": (),
        "overview": (),
    }

    def _charger_actuation_diag(hass: HomeAssistant, coordinator: Any) -> dict[str, Any]:
        """Per-charger actuation truth for the #548 stop-not-taking class.

        For each live charger: the adapter type, the status sensor + raw value
        + classification, the enable switch + its state + whether SEM can drive
        it (``enable_state``), the actual_charging / self_charging verdicts, the
        live power vs the believed setpoint, and the reconciler's last desired
        state + actions + the stop-not-taking counter. This is exactly what's
        needed to tell "SEM never issued the stop" from "SEM issued it but the
        box ignored it" without another round-trip.
        """
        from .coordinator.charger_types import ChargerPower
        from .coordinator.charger_adapters import adapter_for
        from .utils.switch_sense import on_means_paused as _on_means_paused

        out: dict[str, Any] = {}
        devs = getattr(coordinator, "_ev_devices", {}) or {}
        adapters = getattr(coordinator, "_charger_adapters", {}) or {}
        recs = getattr(coordinator, "_charger_reconcilers", {}) or {}

        def _state(eid: str | None) -> str | None:
            if not eid:
                return None
            st = hass.states.get(eid)
            return st.state if st else "<missing>"

        for cid, dev in devs.items():
            adapter = adapters.get(cid)
            rec = recs.get(cid)
            # In observer mode (or before the first per-charger cycle) the
            # adapter isn't cached — build a transient one so the status /
            # enable / actual_charging verdicts are still reported. The
            # reconciler memory (last_actions) only exists when cached.
            adapter_cached = adapter is not None
            if adapter is None:
                try:
                    adapter = adapter_for(dev)
                except Exception:  # noqa: BLE001
                    adapter = None
            entry = {
                "adapter": type(adapter).__name__ if adapter else None,
                "adapter_cached": adapter_cached,
                "charger_service": getattr(dev, "charger_service", None),
                "current_entity": getattr(dev, "current_entity_id", None),
                "current_entity_state": _state(getattr(dev, "current_entity_id", None)),
                "start_stop_entity": getattr(dev, "start_stop_entity", None),
                "start_stop_state": _state(getattr(dev, "start_stop_entity", None)),
                # (#1042) True when the switch is named for the pause, so
                # its "on" is the stop (V2C's "Pause session").
                "start_stop_on_means_paused": _on_means_paused(
                    hass, getattr(dev, "start_stop_entity", None)),
                "status_entity": getattr(dev, "charging_status_entity", None),
                "status_raw": _state(getattr(dev, "charging_status_entity", None)),
                "believed_setpoint_a": getattr(dev, "_current_setpoint", None),
                "session_active": getattr(dev, "_session_active", None),
                # (#940) WHICH mechanism start_session dispatches — the one
                # fact that decides whether the enable switch is the start
                # or merely beside it, and the round-trip #940 needed.
                "session_start_mechanism": (
                    dev.session_start_mechanism()
                    if hasattr(dev, "session_start_mechanism") else None),
                # #553 — SEM's belief that the KEBA runaway-cap energy target
                # is armed (stop arms, start releases).
                "idle_guard_armed": getattr(dev, "_idle_guard_armed", None),
                "power_entity": getattr(dev, "power_entity_id", None),
                "power_w": _state(getattr(dev, "power_entity_id", None)),
            }
            # Adapter verdicts (status class, enable_state, actual_charging).
            if adapter is not None:
                try:
                    if hasattr(adapter, "_status_class"):
                        entry["status_class"] = adapter._status_class()
                except Exception as e:  # noqa: BLE001
                    entry["status_class"] = f"err:{e}"
                try:
                    en, ctrl = adapter.enable_state()
                    entry["enable_state"] = {"enabled": en, "controllable": ctrl}
                except Exception as e:  # noqa: BLE001
                    entry["enable_state"] = f"err:{e}"
                # (#1474) the stop the box keeps: True reads "stop", False
                # reads another option, None cannot say
                try:
                    entry["stop_held"] = adapter.stop_reads_held()
                except Exception as e:  # noqa: BLE001
                    entry["stop_held"] = f"err:{e}"
                # (#1515) in watts, as the reader takes it (a kW sensor's
                # "2.5" is 2500 W, not 2.5 W)
                try:
                    from .coordinator.units import power_state_to_watts
                    _pe = getattr(dev, "power_entity_id", None)
                    pw: Any
                    pw = power_state_to_watts(hass.states.get(_pe)) if _pe else None
                    pw_known = isinstance(pw, (int, float)) and math.isfinite(pw)
                except Exception:  # noqa: BLE001 — a reading, never fatal
                    pw, pw_known = None, False
                if not pw_known:
                    pw = 0.0
                try:
                    # (#1515) a state that is not a number is a dark read,
                    # not 0 W: then only a kept "no draw" read counts
                    p = ChargerPower(charger_id=cid, power_w=pw,
                                     power_known=pw_known,
                                     power_raw_w=pw if pw_known else None)
                    # (#1515) the stop control reads "stopped", no draw
                    entry["stop_in_place"] = adapter.stop_in_place(p)
                    # (#1515) would a dark read still count as stopped now:
                    # a "no draw" read since this stop is kept (a car asleep
                    # on Bluetooth)
                    entry["stop_quiet_kept"] = adapter.stop_in_place(
                        ChargerPower(charger_id=cid, power_known=False,
                                     power_raw_w=None))
                    entry["actual_charging"] = adapter.actual_charging(p)
                    entry["is_self_charging"] = adapter.is_self_charging(p)
                except Exception as e:  # noqa: BLE001
                    entry["actual_charging"] = f"err:{e}"
            # Reconciler memory: what SEM last decided + did, and the
            # stop-not-taking counter (the smoking gun for #548).
            if rec is not None:
                entry["reconciler"] = {
                    "last_desired": getattr(rec, "_last_desired", None),
                    "last_actions": getattr(rec, "_last_actions", None),
                    "consecutive_idle": getattr(rec, "_consecutive_idle_count", None),
                    "charging_intent_active": getattr(rec, "_charging_intent_active", None),
                    "box_session_open": getattr(rec, "_box_session_open", None),  # (#1612)
                    "enable_attempts": getattr(rec, "_enable_attempts", None),
                    "stop_commanded_while_drawing": getattr(rec, "_stop_commanded_while_drawing", None),
                    # (#1474) times SEM set the box's stop back in 24 h
                    "held_stop_writes": sum(
                        1 for t in (getattr(rec, "_held_stop_writes", None) or [])
                        if getattr(rec, "_last_apply_at", 0.0) - t < 86400.0),
                }
            out[cid] = entry
        return out

    async def async_diagnose(call: ServiceCall) -> dict[str, Any]:
        """Return a focused diagnose payload for a section.

        Used by the Configuration tab Diagnose buttons. The output is a
        dict ``{section, payload}`` where ``payload`` has three sub-blocks:

          * ``config``  — the configured option keys for the section
          * ``state``   — the live SEM-published state for the section
          * ``recent_logs`` — last few SEM log lines matching the section

        The frontend renders this as monospace JSON in a modal with a
        Copy-to-clipboard button.
        """
        section = (call.data.get("section") if call.data else None) or "all"
        target = _sem_entry(hass)      # (#1523) no entry is an error
        merged_cfg = {**(target.data or cast("dict[str, Any]", {})), **(target.options or cast("dict[str, Any]", {}))}
        # An entry that did not start still has its settings and its log
        # lines: the report is made without the live values.
        coordinator = getattr(target, "runtime_data", None)
        live: dict[Any, Any]
        live = (coordinator.data or {}) if coordinator else {}

        # Slice the config + state to the section's keys via the
        # dedicated-slicer map. ``state`` is either an explicit key set
        # OR a tuple of prefixes (used by ``ev_chargers`` where the
        # state surface is broad — every per-charger sensor key starts
        # with ``charger_<id>_``).
        if section == "all" or section == "overview":
            config = dict(merged_cfg)
            state = dict(live)
        elif section in _DIAGNOSE_SLICERS:
            opt_keys, state_keys = _DIAGNOSE_SLICERS[section]
            config = {k: merged_cfg.get(k) for k in opt_keys if k in merged_cfg}
            if isinstance(state_keys, tuple):
                # Prefix tuple — match any key starting with one of them.
                state = {
                    k: v for k, v in live.items()
                    if any(k.startswith(p) for p in state_keys)
                }
            else:
                state = {k: live.get(k) for k in state_keys if k in live}
        else:
            # Unknown section name — return empty payload rather than
            # the whole dump (which the user gets via section=all).
            config = {}
            state = {}

        # Last ~20 SEM log lines (or filtered) — reuse the diagnostics
        # log tail logic so behaviour stays consistent.
        try:
            from .diagnostics import _get_recent_sem_logs
            all_logs = await _get_recent_sem_logs(hass)
        except Exception:  # noqa: BLE001
            all_logs = []
        needles = _DIAGNOSE_LOG_NEEDLES.get(section, ())
        if needles:
            recent_logs = [
                ln for ln in all_logs
                if any(n.lower() in ln.lower() for n in needles)
            ][-20:]
        else:
            recent_logs = list(all_logs)[-20:]

        # Read SEM integration version — cached classmethod, warmed off-loop
        # at setup (the previous inline open() was a blocking call in the
        # event loop on every diagnose invocation).
        sem_version = SEMCoordinator._get_version()

        payload: dict[str, Any]
        payload = {
            "version": sem_version,
            "entry_id": target.entry_id,
            "entry_version": f"{target.version}.{getattr(target, 'minor_version', 0)}",
            "config": config,
            "state": state,
            "recent_logs": recent_logs,
        }

        # (#638 G3) Tonight's shadow plan — the 22:00 answer, inspectable on
        # demand (journals rotate; this doesn't). None until the first
        # night-window trigger after startup.
        shadow_plan = (getattr(coordinator, "_energy_plan_shadow", None)
                       if coordinator else None)
        if shadow_plan is not None:
            payload["energy_plan_shadow"] = shadow_plan

        # Layered-trace health summary (1.7.5) — tiny, so EVERY Diagnose
        # button surfaces "is a control layer disagreeing right now?" at a
        # glance. The FULL per-cycle chain is added to the trace / ev_chargers
        # sections below. Best-effort, never raises.
        try:
            payload["trace_health"] = {
                "health": coordinator.trace_health(),  # type: ignore[union-attr]  # a None raises and is caught below
                "mismatch": coordinator.trace_latest_mismatch(),  # type: ignore[union-attr]  # a None raises and is caught below
            }
        except Exception as exc:  # noqa: BLE001
            payload["trace_health"] = {"error": str(exc)}

        # ev_chargers storage split (#462/#464 follow-up). The merged
        # ``config`` block hides whether a charger entry lives in
        # entry.data or entry.options — the load-bearing fact when a
        # per-charger write silently no-ops because the options-side
        # list is partial. Surface both sides so the next triage round
        # doesn't need .storage access.
        if section in ("all", "ev_chargers"):
            def _chargers_brief(side: Any) -> str | list[dict[str, Any | None] | dict[str, str]]:
                lst = (side or {}).get("ev_chargers")
                if not isinstance(lst, list):
                    return "absent"
                return [
                    {
                        "id": c.get("id"),
                        "name": c.get("name"),
                        "charge_mode": c.get("charge_mode"),
                    }
                    if isinstance(c, dict)
                    else {"invalid_entry": type(c).__name__}
                    for c in lst
                ]
            payload["ev_chargers_storage_split"] = {
                "data": _chargers_brief(target.data),
                "options": _chargers_brief(target.options),
            }
            # (#1054) What is stored (which device, what the user set) and
            # what the crawler answers for that device right now — so a
            # report shows both sides of every charger role.
            try:
                from .charger_refs import REFS_KEY, ROLE_KEYS, live_charger_roles
                refs: Any
                refs = (target.options or cast("dict[str, Any]", {})).get(REFS_KEY)
                if isinstance(refs, list):
                    live = live_charger_roles(hass)
                    payload["ev_charger_refs"] = [
                        {
                            "id": r.get("id"),
                            "device_id": r.get("device_id"),
                            "connector": (r.get("settings") or {}).get("connector"),
                            "stored_complete": r.get("stored_complete"),
                            "role_source": {
                                role: ("you" if role in (r.get("overrides") or {})
                                       else "cleared" if role in (r.get("cleared") or ())
                                       # (#1151) kept back for the control check
                                       else "held" if role in (r.get("held") or ())
                                       else "crawler")
                                for role in sorted(ROLE_KEYS)
                                if role in (r.get("overrides") or {})
                                or role in (r.get("cleared") or ())
                                or role in (r.get("held") or ())
                                or role in (r.get("found") or {})
                            },
                            "crawler_now": live.get(cast(str, r.get("device_id"))) or {},
                        }
                        for r in refs if isinstance(r, dict)
                    ]
            except Exception as exc:  # noqa: BLE001 — a diagnose never raises
                payload["ev_charger_refs"] = {"error": str(exc)}

            # #548 actuation truth — the load-bearing facts for "SEM says
            # stop but the charger keeps charging": per charger, the adapter's
            # status read + classification, the enable-switch state SEM sees,
            # whether SEM thinks it can control it, the actual_charging verdict,
            # and what the reconciler last DID. Without this every triage round
            # needs another screenshot. Computed live from the cached
            # adapters/reconcilers/devices — never raises (best-effort).
            try:
                payload["ev_actuation"] = _charger_actuation_diag(hass, coordinator)
            except Exception as exc:  # noqa: BLE001
                payload["ev_actuation"] = {"error": str(exc)}
            # (#1079) devices another party steers, and whether SEM yields
            try:
                _book = getattr(coordinator, "_external_control", None)
                if _book is not None and _book.rows():
                    payload["external_control"] = _book.rows()
            except Exception as exc:  # noqa: BLE001
                payload["external_control"] = {"error": str(exc)}

        if section in ("all", "battery_zones", "battery_scheduler"):
            # (#983) the battery half of the #548 actuation truth: what the
            # power-strategy select READS versus what SEM believes it set, and
            # whether the setpoint was refused. Both were needed to answer
            # #978/#983 and neither was in the download.
            try:
                from .coordinator.battery_diag import battery_actuation_diag
                payload["battery_actuation"] = battery_actuation_diag(
                    hass, coordinator)
            except Exception as exc:  # noqa: BLE001
                payload["battery_actuation"] = {"error": str(exc)}
            # (#820) another integration's refusals that name an entity SEM
            # writes to: they never reach SEM's own log
            try:
                buf = hass.data.get(f"{DOMAIN}_log_buffer")
                if hasattr(buf, "get_foreign_lines"):
                    payload["foreign_log"] = buf.get_foreign_lines()  # type: ignore[union-attr]  # a None raises and is caught below
            except Exception as exc:  # noqa: BLE001
                payload["foreign_log"] = [f"error: {exc}"]

        if section in ("all", "trace", "ev_chargers"):
            # Layered-trace observability (1.7.5) — the recent
            # management→process→integration chain per cycle, plus the current
            # layer-boundary mismatch (acted but observed disagrees) if any.
            # This is the "pull the last 30 cycles and read the chain" tool
            # that would have made the 2026-07-10 EV flap a minutes-long
            # debug. Included on the EV Diagnose button (the primary debug
            # case) as well as the dedicated trace section. Read-only,
            # best-effort, never raises.
            try:
                payload["trace"] = {
                    "health": coordinator.trace_health(),  # type: ignore[union-attr]  # a None raises and is caught below
                    "mismatch": coordinator.trace_latest_mismatch(),  # type: ignore[union-attr]  # a None raises and is caught below
                    "recent": coordinator.trace_recent(30),  # type: ignore[union-attr]  # a None raises and is caught below
                }
            except Exception as exc:  # noqa: BLE001
                payload["trace"] = {"error": str(exc)}

        return {"section": section, "payload": payload}

    hass.services.async_register(
        DOMAIN,
        "diagnose",
        async_diagnose,
        schema=vol.Schema({
            vol.Optional("section", default="all"): cv.string,
        }),
        supports_response=SupportsResponse.ONLY,
    )

    async def async_energy_setup(call: ServiceCall) -> dict[str, Any]:
        """(#1526) ``check`` lists what the user set in SEM that Home
        Assistant's Energy settings do not hold; ``apply`` adds the named
        items. Only adds, and only what the caller names. For admins."""
        from .energy_setup import async_handle_energy_setup
        return await async_handle_energy_setup(hass, call)

    hass.services.async_register(
        DOMAIN,
        "energy_setup",
        async_energy_setup,
        schema=vol.Schema({
            vol.Required("action"): vol.In(["check", "apply"]),
            vol.Optional("gaps"): vol.All(cv.ensure_list, [cv.string]),
            vol.Optional("entry_id"): cv.string,
        }),
        supports_response=SupportsResponse.ONLY,
    )
