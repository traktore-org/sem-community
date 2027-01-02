"""Battery control adapters — encapsulate per-brand command surface.

Unifies the two control axes that pre-v1.7.0 lived in separate
modules:

- the deleted ``BatteryProtectionMixin`` (#624; reactive discharge limiting via
  ``number.set_value`` on a discharge control entity)
- ``force_charge.py`` brand impls (#624; proactive forced
  charge via brand-specific services)

into one :class:`BatteryControlAdapter` protocol with one method
per :class:`BatteryIntent`. Mirrors the EV ``charger_adapters/``
pattern.
"""

from __future__ import annotations

import logging
import re

from .base import BatteryControlAdapter
from .deye import DeyeBatteryAdapter, DeyeCapability, DeyeControlSnapshot
from .generic import GenericBatteryAdapter
from typing import Optional, Any, TYPE_CHECKING, cast

from .goodwe import GoodWeBatteryAdapter
from .huawei import HuaweiBatteryAdapter
from ...utils.log_gate import log_on_change

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

_LOGGER = logging.getLogger(__name__)


def adapter_for(hass: HomeAssistant, config: dict[str, Any]) -> BatteryControlAdapter:
    """Pick the right battery adapter for this battery.

    Auto-detect priority (matches today's
    ``adapter_for`` factory):

    1. Explicit ``battery_charge_platform`` config wins
    2. Huawei Solar integration loaded → HuaweiBatteryAdapter
    3. GoodWe integration loaded → GoodWeBatteryAdapter
    4. Otherwise → GenericBatteryAdapter (switch + number target)

    (#1183) Steps 1–3 name the brand of the install. In a home with more
    than one battery a brand counts only for a battery whose own entities
    belong to it (``_own_brand_domains``): the brand's service calls go to
    the brand's inverter, and a sibling battery would force-charge it.
    """
    platform = (config.get("battery_charge_platform") or "auto").lower()
    if platform == "deye":
        if not _own_deye_battery(hass, config):
            return GenericBatteryAdapter(hass, config)
        return DeyeBatteryAdapter(hass, config)
    if platform == "huawei":
        if "huawei_solar" not in _own_brand_domains(hass, config):
            return GenericBatteryAdapter(hass, config)
        return HuaweiBatteryAdapter(hass, config)
    if platform == "goodwe":
        if "goodwe" not in _own_brand_domains(hass, config):
            return GenericBatteryAdapter(hass, config)
        return GoodWeBatteryAdapter(hass, config)
    if platform == "generic":
        return GenericBatteryAdapter(hass, config)

    # #531: a battery with its OWN AC-coupled control surface (a power-strategy
    # select, or a bidirectional power setpoint — e.g. Sessy) is not a brand DC
    # battery, even when a Huawei/GoodWe integration is loaded for a SIBLING in
    # a mixed fleet; (#1183) nor is any battery whose own entities belong to
    # another integration (``auto_brand``).
    domain = auto_brand(hass, config)
    if domain == "huawei_solar":
        return HuaweiBatteryAdapter(hass, config)
    if domain == "goodwe":
        return GoodWeBatteryAdapter(hass, config)
    return GenericBatteryAdapter(hass, config)


#: The brand integrations auto-detect drives a battery through, in the order
#: a one-battery home asks them, and the platform name each one pins.
_BRAND_DOMAINS: tuple[Any, ...] = (("huawei_solar", "huawei"), ("goodwe", "goodwe"))


def _own_control_surface(config: dict[str, Any]) -> bool:
    """(#531) A battery with its own AC-coupled control: a power-strategy
    select, a bidirectional setpoint or a power-direction entity (#869)."""
    return bool(config.get("battery_strategy_control_entity")
                or config.get("battery_setpoint_bidirectional")
                or config.get("battery_power_direction_entity"))


def _own_brand_domains(hass: HomeAssistant, config: dict[str, Any]) -> tuple[Any, ...]:
    """(#1183) The brand integrations this battery may be driven through.

    A home with one battery: every brand. The integration loaded there is
    the battery's own, and ``battery_fleet_size`` is unset outside the
    coordinator's per-battery context.

    A home with more batteries: only the brand that the battery's own
    entities belong to (``battery_own_entity_ids``, set per battery by
    ``_battery_adapter_context``), asked of the entity registry. A brand
    loaded for another battery is not this battery's. No brand among them,
    two brands, or a registry that does not answer: none, and the battery
    gets the generic adapter, which sends nothing to a brand's inverter.
    """
    try:
        fleet = int(config.get("battery_fleet_size") or 1)
    except (TypeError, ValueError):
        fleet = 1
    if fleet <= 1:
        return tuple(domain for domain, _name in _BRAND_DOMAINS)
    own = config.get("battery_own_entity_ids") or ()
    try:
        from homeassistant.helpers import entity_registry as er
        reg = er.async_get(hass)
        platforms = {
            str(getattr(reg.async_get(eid), "platform", "") or "")
            for eid in own if isinstance(eid, str) and eid
        }
    except Exception as err:  # noqa: BLE001 — no registry answer is no brand
        log_on_change(
            _LOGGER, "battery_brand_registry", logging.WARNING,
            "cannot read the entity registry to find a battery's brand, so "
            "it is driven as a generic battery (#1183): %s", err)
        return ()
    found = tuple(domain for domain, _name in _BRAND_DOMAINS
                  if domain in platforms)
    return found if len(found) == 1 else ()


_ENTITY_ID = re.compile(r"^[a-z_]+\.[a-z0-9_]+$")


def _deye_control_entities(config: dict[str, Any]) -> tuple[Any, ...]:
    """The entities the config names as Deye controls: every ``deye_*``
    value shaped like an entity id, and each slot of ``deye_program_groups``."""
    found: list[Any] = []
    for key, value in config.items():
        if not str(key).startswith("deye_"):
            continue
        if isinstance(value, str) and _ENTITY_ID.match(value):
            found.append(value)
        elif key == "deye_program_groups" and isinstance(value, (list, tuple)):
            for group in value:
                if isinstance(group, dict):
                    found.extend(v for v in group.values()
                                 if isinstance(v, str) and _ENTITY_ID.match(v))
    return tuple(dict.fromkeys(found))


def program_group_setup(config: dict[str, Any]) -> tuple[Any, ...]:
    """(#1158) How this install is set up for program groups, for the
    roster: ``(the control entities the config names, is the platform
    pinned to it)``. The one place that knows; the adapter choice above
    and the proposals read the same answer."""
    config = config or {}
    pinned = str(config.get("battery_charge_platform") or "").lower() == "deye"
    return _deye_control_entities(config), pinned


def _own_deye_battery(hass: HomeAssistant, config: dict[str, Any]) -> bool:
    """(#1273) Is this battery the one the Deye controls belong to?

    Deye has no single integration to name, so the config's own control
    entities stand in: in a home with more than one battery, the battery's
    own entities must share an integration with them. A home with one
    battery: yes. No shared integration, or a registry that does not
    answer: no, and the battery gets the generic adapter, which sends
    nothing to the Deye inverter's work mode or programs.
    """
    try:
        fleet = int(config.get("battery_fleet_size") or 1)
    except (TypeError, ValueError):
        fleet = 1
    if fleet <= 1:
        return True
    own = config.get("battery_own_entity_ids") or ()
    try:
        from homeassistant.helpers import entity_registry as er
        reg = er.async_get(hass)

        def _platforms(ids: tuple[Any, ...]) -> set[str]:
            return {
                str(getattr(reg.async_get(eid), "platform", "") or "")
                for eid in ids if isinstance(eid, str) and eid
            } - {""}

        return bool(_platforms(own)
                    & _platforms(_deye_control_entities(config)))
    except Exception as err:  # noqa: BLE001 — no registry answer is no match
        log_on_change(
            _LOGGER, "battery_deye_registry", logging.WARNING,
            "cannot read the entity registry to tell the Deye battery, so "
            "this one is driven as a generic battery (#1273): %s", err)
        return False


def auto_brand(hass: HomeAssistant, config: dict[str, Any]) -> "Optional[str]":
    """The brand integration auto-detect drives this battery through, or
    None for the generic adapter.

    A battery with its OWN AC-coupled control surface (#531, e.g. Sessy)
    is not a brand DC battery. Otherwise the first of its brands
    (``_own_brand_domains``) that is loaded. Checks BOTH legacy
    ``hass.data`` and loaded config entries — modern integrations (incl.
    recent huawei_solar) store state in ``entry.runtime_data`` and never
    populate ``hass.data`` (#523: a real Huawei battery fell back to the
    Generic adapter and lost its force-discharge path).
    """
    if _own_control_surface(config):
        return None
    try:
        for domain in _own_brand_domains(hass, config):
            if _integration_loaded(hass, domain):
                return cast("Optional[str]", domain)
    except (AttributeError, TypeError):
        pass
    return None


def pinned_generic_brand(hass: HomeAssistant, config: dict[str, Any]) -> "Optional[str]":
    """(#900) The brand a ``generic`` install would auto-detect to — or None.

    The options wizard used to offer generic / deye only and default to
    generic, so a Huawei or GoodWe install that walked that page once came
    out explicitly pinned to the generic adapter: no forcible charge, no
    #538 idempotent writes. The stored value is indistinguishable from a
    real choice, so the factory keeps honouring it; this names the case so
    a Repair can tell the user. A generic battery with its OWN control
    surface (a Sessy beside a Huawei fleet, #531) is a real choice and is
    not named.
    """
    if not _pinnable(config):
        return None
    # (#1183) the brand THIS battery would auto-detect to, not the install's
    return dict(_BRAND_DOMAINS).get(auto_brand(hass, config) or "")


def _pinnable(config: dict[str, Any]) -> bool:
    """A generic pin without its own control surface — the case #900 names."""
    platform = (config.get("battery_charge_platform") or "auto").lower()
    if platform != "generic":
        return False
    return not _own_control_surface(config)


def pinned_generic_pending(hass: HomeAssistant, config: dict[str, Any]) -> bool:
    """(#933) Could ``pinned_generic_brand``'s None still become a brand?

    True for a generic pin while a Huawei/GoodWe config entry exists that has
    not finished loading — HA reports ``is_running`` from ``starting`` on,
    and an entry in SETUP_RETRY is not loaded. That None is "not yet", not
    "no"."""
    if not _pinnable(config):
        return False
    for domain in _own_brand_domains(hass, config):    # (#1183)
        try:
            if (hass.config_entries.async_entries(domain)
                    and not _integration_loaded(hass, domain)):
                return True
        except (AttributeError, TypeError):
            continue
    return False


def stand_in(adapter: Any) -> bool:
    """(#1570) Is ``adapter`` a generic one the battery cycle will still swap
    for its brand's? Built before Huawei/GoodWe finished loading, it answers
    for itself, not for the battery ("no sale control", "no charge
    control"), so those answers are "not yet", not "no".

    True for a generic adapter on the auto platform, with no control surface
    of its own (#531), when one of its own brands (#1183) has a config entry
    that is not disabled: loaded, the swap comes next cycle; not loaded yet,
    it comes when it loads (#933's "not yet"). Reads only."""
    if type(adapter).__name__ != "GenericBatteryAdapter":
        return False
    config = getattr(adapter, "_config", None)
    hass = getattr(adapter, "_hass", None)
    if not isinstance(config, dict) or hass is None:
        return False
    if ((config.get("battery_charge_platform") or "auto").lower() != "auto"
            or _own_control_surface(config)):
        return False
    for domain in _own_brand_domains(hass, config):
        try:
            entries = hass.config_entries.async_entries(domain)
        except (AttributeError, TypeError):
            continue
        if isinstance(entries, (list, tuple)) and any(
                not getattr(e, "disabled_by", None) for e in entries):
            return True
    return False


def _integration_loaded(hass: HomeAssistant, domain: str) -> bool:
    """True if ``domain`` is set up — robust to hass.data vs runtime_data."""
    if not hass:
        return False
    if domain in getattr(hass, "data", {}):
        return True
    try:
        entries = hass.config_entries.async_entries(domain)
    except (AttributeError, TypeError):
        return False
    return any(
        getattr(getattr(e, "state", None), "value", None) == "loaded"
        or str(getattr(e, "state", "")) == "ConfigEntryState.LOADED"
        for e in entries
    )


#: (#1528) Settings of a brand's adapter that no screen shows, each with the
#: value the adapter uses when nothing is stored. The going-away notice
#: (``going_away.py``) lists them from here: a generic file names no brand
#: (#855).
HIDDEN_SETTINGS: tuple[tuple[str, Any], ...] = ()

#: (#1528) Settings of a brand's adapter that are gone: the entry migration
#: takes a stored one out and ``set_option`` refuses it.
REMOVED_SETTINGS: tuple[str, ...] = (
    "deye_snapshot_max_age_s",
)

__all__ = [
    "BatteryControlAdapter",
    "HIDDEN_SETTINGS",
    "REMOVED_SETTINGS",
    "DeyeBatteryAdapter",
    "DeyeCapability",
    "DeyeControlSnapshot",
    "HuaweiBatteryAdapter",
    "GoodWeBatteryAdapter",
    "GenericBatteryAdapter",
    "adapter_for",
    "auto_brand",
    "program_group_setup",
]
