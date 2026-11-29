"""Load management device discovery for SEM Solar Energy Management."""
from __future__ import annotations

import logging
from typing import Dict, Final, List, Optional, Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry

from ..ha_energy_reader import (
    read_energy_dashboard_config,
    get_all_individual_devices,
    _find_load_power_sensor,
)
from ..coordinator.units import finite_float
from .host_guard import looks_like_host

_LOGGER = logging.getLogger(__name__)


# (#745) Domains whose entity STATE is an authoritative on/off answer for a
# load. A device's own ``switch.*`` / ``light.*`` / ``input_boolean.*`` is the
# ground truth for "is it on" even when its power sensor idles below its
# reporting floor — a Shelly PM or a Powercalc-backed light drawing under a watt
# publishes ``0 W``, so power alone reads it as OFF while the switch says ON. A
# ``number.*`` current control (EV amperage) or an integration *service* string
# carries no on/off state, so those fall back to power.
_ONOFF_CONTROL_DOMAINS = frozenset(
    {"switch", "light", "input_boolean", "fan", "humidifier", "siren", "remote"}
)

# (#781) The two ``entity_category`` values HA uses to say "this entity is NOT
# the device's primary control" — a knob or a readout, never a load. Named
# explicitly rather than tested for truthiness so an unrecognised value keeps
# the load: this filter may only ever act on a positive, known answer.
_CONFIG_SURFACE_CATEGORIES = frozenset({"config", "diagnostic"})


def setpoint_is_running(hass: HomeAssistant, entity_id: str) -> Optional[bool]:
    """(#880) Is a watt-setpoint control commanding a draw? ``None`` = can't tell.

    A ``number``/``input_number`` control has no on/off state — its VALUE is
    the command — so both twins below used to read it as OFF and a
    watt-modulating load was invisible to the shedder: never a shed
    candidate, its kilowatts booked as *uncontrolled*, and a Repair filed
    saying SEM does not control a load SEM is driving.

    "Running" is "above the floor the entity itself declares", because that
    floor is what ``PowerSetpointDevice.deactivate`` writes to stop it.
    """
    domain = str(entity_id or "").split(".", 1)[0]
    if domain not in ("number", "input_number"):
        return None
    # A WATT setpoint commands the draw, so its value answers "is it
    # running". An AMPERE one only sets a CEILING — the car decides whether
    # to take it — so a charger sitting at 16 A and drawing nothing is not
    # running, and #745's power fallback is right for those. The same unit
    # rule (#749) tells them apart, and it also answers "can I read this at
    # all": ``None`` covers unavailable, unknown and unparseable together.
    # require_explicit_unit: only an entity that SAYS it is watts speaks for
    # itself. A bare number could be anything, and #745's rule — the power
    # reading wins, because it is a measurement and a setpoint is only an
    # intention — is the safer answer when nobody said.
    from ..coordinator.power_control import native_power_scale
    if native_power_scale(hass, entity_id, require_explicit_unit=True) is None:
        return None
    state = hass.states.get(entity_id)
    try:
        value = finite_float(state.state)
    except (TypeError, ValueError, AttributeError):
        return None
    attrs = getattr(state, "attributes", None) or {}
    try:
        floor = float(attrs.get("min", 0.0))
    except (TypeError, ValueError):
        floor = 0.0
    return value > floor


def resolve_load_is_on(
    hass: HomeAssistant, control_entity: Optional[str], current_power: float
) -> bool:
    """(#745) Authoritative on/off for a load row.

    Prefer the device's OWN control entity when it is an on/off-semantic domain:
    its state is ground truth even when the power sensor reads ``0 W`` below its
    reporting floor. Fall back to ``power > 0`` when there is no such entity, it
    is unavailable/unknown, or its domain has no on/off state (a current
    ``number.*``, an integration service). This is the DISPLAY-side twin of the
    control-side :meth:`LoadDeviceDiscovery.get_device_current_state`; both read
    the switch first, and differ only in the fallback for an unreadable switch —
    control fails safe to OFF (never assume a device is running), display falls
    back to observed power (never hide a device that is drawing). The
    ``get_devices_for_sensor`` card payload had lost the switch read entirely,
    reporting the opposite of what the switch said — that is the bug.
    """
    if control_entity and isinstance(control_entity, str):
        domain = control_entity.split(".", 1)[0]
        if domain in _ONOFF_CONTROL_DOMAINS:
            state = hass.states.get(control_entity)
            if state and state.state not in ("unknown", "unavailable", None, ""):
                return str(state.state).strip().lower() in ("on", "true", "1")
        # (#880) a watt setpoint's VALUE is its on/off state.
        running = setpoint_is_running(hass, control_entity)
        if running is not None:
            return running
    return (current_power or 0) > 0


#: (#1419) Entity domains whose presence makes a device a security device:
#: a camera, an alarm panel, a siren. A ``lock`` counts too, unless Home
#: Assistant's own metadata marks it as an appliance setting (see
#: ``_is_setting_lock``) — a washer, heat pump or TRV often carries a child
#: lock and is still a load.
SECURITY_DOMAINS: Final = frozenset({"camera", "alarm_control_panel", "siren"})
LOCK_DOMAIN: Final = "lock"
#: Markers of a CHILD lock — an appliance setting, not a lock — read ONLY
#: from the integration's own ``translation_key``, never from an entity_id or
#: a name. "Key lock" is no marker: ``front_door_key_lock`` is a door.
_SETTING_LOCK_WORDS: Final = ("child_lock", "childlock")


def _category(entry) -> str:
    cat = getattr(entry, "entity_category", None)
    return str(getattr(cat, "value", cat) or "").lower()


def _is_setting_lock(entry) -> bool:
    """A lock entity that HA's own metadata marks as an appliance setting."""
    if _category(entry) in ("config", "diagnostic"):
        return True
    declared = str(getattr(entry, "translation_key", "") or "").lower()
    return any(w in declared for w in _SETTING_LOCK_WORDS)


def security_role(entries) -> str:
    """(#1419) ``"security"``, ``"lock"`` or ``""`` for a device's entries.

    ``security``: a camera, alarm panel or siren — never a load, whoever asks.
    ``lock``: a lock that HA's metadata does not mark as a child lock. Treated
    as a door lock (the safe side): never listed or auto-paired; a user who
    knows it is an appliance can still add it with Add a device, and a
    Repair names it so nothing is lost silently.
    """
    entries = list(entries)
    if any(e.entity_id.split(".", 1)[0] in SECURITY_DOMAINS for e in entries):
        return "security"
    if any(e.entity_id.split(".", 1)[0] == LOCK_DOMAIN and not _is_setting_lock(e)
           for e in entries):
        return "lock"
    return ""


def security_role_of(hass: HomeAssistant, entity_id: Optional[str]) -> str:
    """(#1419) The security role of the device this entity belongs to.

    Registry-driven and conservative: an entity the registry does not know
    is judged on its own domain only.
    """
    if not entity_id:
        return ""
    domain = entity_id.split(".", 1)[0]
    own = "security" if domain in SECURITY_DOMAINS else (
        "lock" if domain == LOCK_DOMAIN else "")
    try:
        reg = entity_registry.async_get(hass)
        entry = reg.async_get(entity_id)
        if entry is None or not entry.device_id:
            if own == "lock" and entry is not None and _is_setting_lock(entry):
                return ""
            return own
        siblings = entity_registry.async_entries_for_device(
            reg, entry.device_id, include_disabled_entities=True)
    except Exception:  # noqa: BLE001 — an unreadable registry decides nothing
        return "security" if own == "security" else ""
    return security_role(siblings)


def is_security_entity(hass: HomeAssistant, entity_id: Optional[str], *,
                       chosen: bool = False) -> bool:
    """(#1419) Does SEM leave this entity's device alone?

    A security device (camera, alarm panel, siren, a door lock) never appears
    in SEM's device list and its switches are never auto-paired as a load's
    control. Its energy still counts: home consumption comes from the meters.

    ``chosen``: the user named this entity themselves (Add a device, a
    control mapping, a schedule). A camera, alarm or siren is refused even
    then; a device whose only evidence is an unmarked lock is allowed, since
    the user knows it is an appliance.
    """
    role = security_role_of(hass, entity_id)
    return role == "security" or (role == "lock" and not chosen)


#: (#1443) The keys of a control row that name an entity, and the service
#: parameters that carry one (``{"entity_id": "<value>"}``).
_CONTROL_ENTITY_KEYS: Final = ("entity", "entity_id", "control_entity", "switch_entity")
_ENTITY_PARAMS: Final = ("entity_id", "entity")


def is_security_service(service: Any) -> bool:
    """(#1443) Is this service call one a security device answers?

    A service control has no entity to judge, so its DOMAIN is judged: a
    camera, an alarm panel, a siren or a lock is never switched by a load row,
    whatever the user typed. (A lock service is refused outright: with no
    entity there is no metadata that could mark it a child lock.)
    """
    domain = str(service or "").split(".", 1)[0].strip().lower()
    return domain in SECURITY_DOMAINS or domain == LOCK_DOMAIN


def _control_entities(control: Any) -> List[str]:
    """Every entity id a control row names: its own keys, a service's
    ``entity_id`` parameter values, and an ``entity_id`` in its data/target."""
    if not isinstance(control, dict):
        return []
    found: List[str] = []

    def _add(value: Any) -> None:
        if isinstance(value, str) and "." in value:
            found.append(value.strip())
        elif isinstance(value, (list, tuple)):
            for v in value:
                _add(v)

    for key in _CONTROL_ENTITY_KEYS:
        _add(control.get(key))
    if str(control.get("param") or "") in _ENTITY_PARAMS:
        _add(control.get("shed_value"))
        _add(control.get("restore_value"))
    for holder in ("data", "target", "service_data"):
        block = control.get(holder)
        if isinstance(block, dict):
            _add(block.get("entity_id"))
    return found


def is_security_control(hass: HomeAssistant, control: Any, *,
                        chosen: bool = True) -> bool:
    """(#1443) THE one question for a load row's control: does it reach a
    security device? True when its service is a security service, or any
    entity it names belongs to a security device.

    One predicate for the control-mapping service, the saved-mapping check at
    boot, the heat-pump relay fields and the load manager's write seam — the
    same rule as :func:`is_security_entity`, applied to the whole row.
    """
    if not isinstance(control, dict):
        return False
    if is_security_service(control.get("service")):
        return True
    return any(is_security_entity(hass, entity, chosen=chosen)
               for entity in _control_entities(control))


class LoadDeviceDiscovery:
    """Auto-discover controllable devices for load management."""

    def __init__(self, hass: HomeAssistant):
        """Initialize device discovery."""
        self.hass = hass
        self._entity_registry = entity_registry.async_get(hass)

    def is_not_a_control(self, entity_id: Optional[str]) -> bool:
        """(#1419) Never pair this entity as a load's control: a device's own
        setting (#781) or any entity of a security device."""
        return self.is_config_surface(entity_id) or is_security_entity(
            self.hass, entity_id)

    def is_config_surface(self, entity_id: Optional[str]) -> bool:
        """(#781) Is this entity a device's own configuration / diagnostic
        knob rather than a control surface?

        HA already answers this, and the answer is not guessable from the
        entity_id: ``entity_category`` exists precisely to mark an entity as
        NOT the device's primary control. A WLED strip publishes
        ``switch.*_umkehren`` / ``_einfrieren`` / ``_nachtlicht`` / sync
        toggles — every one CONFIG — and pattern discovery, which admits any
        ``switch.*`` it can pair with a power sensor, registered 24 of them as
        sheddable loads on onkelfu's install. A peak event would then flip an
        LED strip's *reverse* setting hunting for watts it never drew.

        Registry-driven like the #744 light filter, and equally conservative:
        an entity the registry does not know (a template switch, a YAML
        helper) has no category to read, and absence of evidence filters
        nothing. Same for a category HA might add later — only the two values
        that actually mean "not the primary control" filter, so this can only
        ever remove a load on a positive, named answer.
        """
        if not entity_id:
            return False
        try:
            entry = self._entity_registry.async_get(entity_id)
        except Exception:  # noqa: BLE001 — an unreadable registry filters nothing
            return False
        if entry is None:
            return False
        category = getattr(entry, "entity_category", None)
        if category is None:
            return False
        name = str(getattr(category, "value", category)).lower()
        return name in _CONFIG_SURFACE_CATEGORIES

    def _control_name_matches(self, base_name: str, candidate: str) -> bool:
        """(#781) Does this candidate control THIS load's channel?

        The control side may not use a loose name match. The old
        ``_names_match`` (gone with pattern discovery, #1419) stripped every
        digit as its last resort — and on a multi-channel device the digit
        IS the channel, so ``shelly_kanal_1`` and ``shelly_kanal_2`` clean to
        the same string. A bare substring test is wrong the same way, one
        character later: ``shelly_kanal_1`` is inside ``shelly_kanal_10``.

        The asymmetry with the power-sensor side is deliberate. A misbound
        meter reports the wrong watts; a misbound *control* actuates the
        wrong circuit — SEM shedding the freezer believing it is the towel
        heater. So a match must survive with its digits intact: the same
        name, or the same name extended at an ``_`` boundary (``_relay``
        names the channel, it does not renumber it). Anything looser is not
        a weaker answer, it is a wrong one, and "no control found" —
        monitoring only — is the honest result.
        """
        if not base_name or not candidate:
            return False
        if base_name == candidate:
            return True
        for long, short in ((candidate, base_name), (base_name, candidate)):
            if len(long) <= len(short):
                continue
            if long.startswith(short) and long[len(short)] == "_":
                return True
            if long.endswith(short) and long[-len(short) - 1] == "_":
                return True
        return False

    def get_all_entities(self) -> List[str]:
        """Get all available entity IDs."""
        return list(self.hass.states.async_entity_ids())

    def _is_light_fixture(self, energy_sensor: str) -> bool:
        """(#744) Is this ED consumer a light fixture — a device whose only
        on/off surface is ``light.*``?

        Lights have no energy-management use case: not shiftable, not a
        surplus sink, and shedding a 30 W dimmer is user-hostile for
        savings that round to zero. They only ever arrived in SEM as a
        side effect of Energy-Dashboard consumption monitoring — and then
        displayed wrong on/off state, because a dimmer idling below its
        power sensor's floor is exactly the shape the power heuristic
        cannot judge (Azlinon's Matter dimmers, #744/#745). HA's own
        dashboard keeps monitoring them; SEM skips them at import. A
        metering smart PLUG feeding a lamp is kept — the switch is a real
        control surface. The explicit ``register_surplus_device`` path is
        deliberately unfiltered (a relay exposed as ``light.*`` is a user
        decision, not a discovery guess).
        """
        try:
            entry = self._entity_registry.async_get(energy_sensor)
            if not entry or not entry.device_id:
                return False
            siblings = entity_registry.async_entries_for_device(
                self._entity_registry, entry.device_id,
                include_disabled_entities=True,
            )
            # (#781) Only a PRIMARY switch counts as "this fixture has a real
            # control surface". A WLED strip carries ``switch.*`` siblings that
            # are all CONFIG knobs (reverse, freeze, nightlight, sync), so the
            # bare domain test read it as a metering plug and imported it.
            domains = {
                e.entity_id.split(".", 1)[0] for e in siblings
                if not self.is_config_surface(e.entity_id)
            }
            return "light" in domains and "switch" not in domains
        except Exception:  # noqa: BLE001 — an unreadable registry filters nothing
            return False

    async def discover_from_energy_dashboard(self) -> Dict[str, Dict]:
        """Discover devices from HA Energy Dashboard individual devices.

        This method reads the 'Individual devices' section from the Energy Dashboard
        and creates load management device entries for each. It uses the new
        discover_control_for_energy_device() method to find control entities.

        Returns:
            Dict with device_id as key, device info as value including:
            - power_entity: Power sensor for monitoring
            - energy_entity: Energy sensor from Energy Dashboard
            - control: Dict with control type, entity/service, and discovery method
            - has_control_handle: True if a control method was found (#780)
        """
        _LOGGER.info("Discovering devices from Energy Dashboard individual devices...")

        energy_config = await read_energy_dashboard_config(self.hass)
        if not energy_config:
            _LOGGER.warning("Energy Dashboard not configured, no devices to discover")
            return {}

        individual_devices = get_all_individual_devices(energy_config, self.hass)
        if not individual_devices:
            _LOGGER.info("No individual devices configured in Energy Dashboard")
            return {}

        discovered_devices = {}

        for device in individual_devices:
            energy_sensor = device.get("energy_sensor", "")
            power_sensor = device.get("power_sensor")
            name = device.get("name", "")
            is_ev = device.get("is_ev", False)

            # (#744) Lights are filtered out at the door — see
            # _is_light_fixture. One line says so, so an absent row is a
            # decision, not a mystery.
            if not is_ev and self._is_light_fixture(energy_sensor):
                _LOGGER.info(
                    "Skipping Energy Dashboard device '%s' (%s): light "
                    "fixture — monitored by HA's Energy Dashboard, not "
                    "imported into SEM (no energy-management use case)",
                    name, energy_sensor,
                )
                continue

            # Generate device ID from energy sensor
            device_id = self._generate_device_id_from_energy_sensor(energy_sensor)

            # Auto-discover control method using new unified discovery
            control = self.discover_control_for_energy_device(energy_sensor, power_sensor)

            # For backwards compatibility, also set switch_entity if control is a switch
            switch_entity = None
            if control and control.get("type") == "switch":
                switch_entity = control.get("entity")

            # (#744) Derive the load's own companion power sensor when the Energy
            # Dashboard carries no power link (the common case — its UI collects
            # only the kWh sensor), so a power-only load reads real watts instead
            # of 0. AFTER control discovery on purpose: the derived sensor must
            # not widen brand-based control eligibility (see device_registry /
            # BUG_CLASSES #10). Read-only; control already decided above.
            if not power_sensor:
                power_sensor = _find_load_power_sensor(self.hass, energy_sensor)

            # Validate power sensor if provided
            if power_sensor:
                power_state = self.hass.states.get(power_sensor)
                if not power_state or power_state.state in ("unknown", "unavailable"):
                    _LOGGER.debug(f"Power sensor {power_sensor} not available for {name}")
                    power_sensor = None

            discovered_devices[device_id] = {
                "power_entity": power_sensor,
                "energy_entity": energy_sensor,
                "switch_entity": switch_entity,  # Backwards compatible
                "control": control,  # New control config
                "friendly_name": name,
                "device_type": "ev_charger" if is_ev else "individual_device",
                "description": f"Energy Dashboard: {name}",
                "source": "energy_dashboard",
                "power_rating": self._get_device_power_rating(power_sensor) if power_sensor else 0.0,
                "is_available": True,
                "priority": 8 if is_ev else 5,  # EV chargers higher priority (shed first)
                "is_critical": looks_like_host(name, energy_sensor),  # (#896)
                # (#780) capability, stated by the only thing that knows it.
                "has_control_handle": control is not None,
                "user_hands_off": False,
                "is_controllable": control is not None,  # LEGACY — derived
                "is_ev": is_ev,
            }

            if control:
                control_desc = f"{control['type']} -> {control.get('entity', control.get('service'))}"
                _LOGGER.info(
                    f"Discovered Energy Dashboard device: {device_id} "
                    f"(power={power_sensor}, control={control_desc}, via={control.get('discovered_via')})"
                )
            else:
                _LOGGER.info(
                    f"Discovered Energy Dashboard device (monitoring only): {device_id} "
                    f"(power={power_sensor}, no control found)"
                )

        _LOGGER.info(f"Energy Dashboard discovery complete: found {len(discovered_devices)} devices")
        return discovered_devices

    def _generate_device_id_from_energy_sensor(self, energy_sensor: str) -> str:
        """Generate a device ID from an energy sensor entity ID."""
        if "." in energy_sensor:
            name = energy_sensor.split(".", 1)[1]
        else:
            name = energy_sensor

        # Remove common suffixes
        for suffix in ["_energy", "_total_energy", "_consumption", "_power"]:
            if name.endswith(suffix):
                name = name[:-len(suffix)]
                break

        return f"energy_dashboard_{name}"

    def discover_control_for_energy_device(
        self, energy_sensor: str, power_sensor: Optional[str] = None
    ) -> Optional[Dict[str, Any]]:
        """Auto-discover control entity for an Energy Dashboard device.

        Uses multiple discovery strategies in order of reliability:
        1. Device Registry - find control entities belonging to same device
        2. Name matching - match by base name patterns
        3. Integration patterns - KEBA, Shelly, etc. specific services

        Args:
            energy_sensor: The energy sensor entity ID from Energy Dashboard
            power_sensor: Optional power sensor entity ID

        Returns:
            Control config dict with type, entity/service, and discovery method,
            or None if no control found.
        """
        control = None

        # Strategy 1: Device Registry (most reliable)
        energy_entry = self._entity_registry.async_get(energy_sensor)
        if energy_entry and energy_entry.device_id:
            control = self._find_control_in_device(energy_entry.device_id)
            if control:
                control["discovered_via"] = "device_registry"
                _LOGGER.info(
                    f"Found control for {energy_sensor} via device registry: "
                    f"{control['type']} -> {control.get('entity', control.get('service'))}"
                )
                return control

        # Strategy 2: Name-based matching (fallback)
        base_name = self._extract_base_name(energy_sensor)
        control = self._find_control_by_name(base_name)
        if control:
            control["discovered_via"] = "name_matching"
            _LOGGER.info(
                f"Found control for {energy_sensor} via name matching: "
                f"{control['type']} -> {control.get('entity')}"
            )
            return control

        # Strategy 3: Integration-specific patterns (KEBA, etc.)
        control = self._find_control_by_integration(energy_sensor, power_sensor)
        if control:
            control["discovered_via"] = "integration_pattern"
            _LOGGER.info(
                f"Found control for {energy_sensor} via integration pattern: "
                f"{control['type']} -> {control.get('entity', control.get('service'))}"
            )
            return control

        _LOGGER.debug(f"No control method found for {energy_sensor}")
        return None

    def _find_control_in_device(self, device_id: str) -> Optional[Dict[str, Any]]:
        """Find control entities belonging to same device.

        Priority order:
        1. switch.* entities (on/off control)
        2. number.* entities with 'current' in name (amperage control)
        3. input_boolean.* entities (automation triggers)

        Args:
            device_id: The device ID from entity registry

        Returns:
            Control config dict or None
        """
        device_entities = entity_registry.async_entries_for_device(
            self._entity_registry, device_id
        )

        # (#781) A device's configuration knobs are not its control surface,
        # at any priority. WLED publishes only CONFIG switches beside its
        # light, so "the first switch on this device" handed a strip's
        # nightlight toggle to load management as an actuator. Strict, not
        # preferential: falling back to a categorized entity when a device has
        # no primary control is exactly the harm — "monitoring only" is the
        # honest answer there.
        device_entities = [
            e for e in device_entities if not self.is_not_a_control(e.entity_id)
        ]

        # Priority 1: Switch entities
        for entry in device_entities:
            if entry.entity_id.startswith("switch.") and not entry.disabled_by:
                state = self.hass.states.get(entry.entity_id)
                # Trust entity registry even if state not yet loaded at startup
                if not state or state.state not in ("unavailable",):
                    return {
                        "type": "switch",
                        "entity": entry.entity_id,
                    }

        # Priority 2: Number entities for current control (EV chargers)
        for entry in device_entities:
            entity_lower = entry.entity_id.lower()
            if entry.entity_id.startswith("number.") and not entry.disabled_by and (
                "current" in entity_lower or "ampere" in entity_lower or "amp" in entity_lower
            ):
                state = self.hass.states.get(entry.entity_id)
                # Get original value if state is available
                original_value = None
                min_value = 0
                max_value = 32
                if state and state.state not in ("unavailable", "unknown"):
                    try:
                        original_value = finite_float(state.state)
                    except (ValueError, TypeError):
                        pass
                    min_value = state.attributes.get("min", 0)
                    max_value = state.attributes.get("max", 32)

                return {
                    "type": "current",
                    "entity": entry.entity_id,
                    "original_value": original_value,
                    "min_value": min_value,
                    "max_value": max_value,
                }

        # Priority 3: Input boolean (for automation-based control)
        for entry in device_entities:
            if entry.entity_id.startswith("input_boolean.") and not entry.disabled_by:
                state = self.hass.states.get(entry.entity_id)
                if not state or state.state not in ("unavailable",):
                    return {
                        "type": "input_boolean",
                        "entity": entry.entity_id,
                    }

        return None

    def _find_control_by_name(self, base_name: str) -> Optional[Dict[str, Any]]:
        """Find control entity by matching base name patterns.

        (#781) The partial match below accepts any ``switch.*`` merely
        CONTAINING the base name — for a WLED strip that is
        ``switch.wled_treppe_umkehren``, and SEM would then "control" the load
        by flipping its reverse setting. A configuration/diagnostic entity is
        never a control surface; see :meth:`is_config_surface`.

        Args:
            base_name: Base name extracted from energy sensor

        Returns:
            Control config dict or None
        """
        all_entities = self.get_all_entities()

        # Try switch patterns
        switch_patterns = [
            f"switch.{base_name}",
            f"switch.{base_name}_switch",
            f"switch.{base_name}_power",
            f"switch.{base_name}_outlet",
        ]

        for switch in switch_patterns:
            if switch in all_entities and not self.is_not_a_control(switch):
                state = self.hass.states.get(switch)
                if state and state.state not in ("unknown", "unavailable"):
                    return {
                        "type": "switch",
                        "entity": switch,
                    }

        # (#781) Then a switch naming the SAME channel — exact base name
        # first, a boundary extension only as the fallback. See
        # :meth:`_control_name_matches` for why a looser hit is refused
        # outright rather than accepted as second best.
        boundary: Optional[str] = None
        for entity in all_entities:
            if not entity.startswith("switch.") or self.is_not_a_control(entity):
                continue
            candidate = self._extract_base_name(entity)
            if not self._control_name_matches(base_name, candidate):
                continue
            state = self.hass.states.get(entity)
            if not state or state.state in ("unknown", "unavailable"):
                continue
            if candidate == base_name:
                return {"type": "switch", "entity": entity}
            if boundary is None:
                boundary = entity
        if boundary is not None:
            return {"type": "switch", "entity": boundary}

        # Try number entities for current control
        current_patterns = [
            f"number.{base_name}_current",
            f"number.{base_name}_charging_current",
            f"number.{base_name}_max_current",
        ]

        for number in current_patterns:
            if number in all_entities:
                state = self.hass.states.get(number)
                if state and state.state not in ("unknown", "unavailable"):
                    try:
                        original_value = finite_float(state.state)
                    except (ValueError, TypeError):
                        original_value = None

                    return {
                        "type": "current",
                        "entity": number,
                        "original_value": original_value,
                        "min_value": state.attributes.get("min", 0),
                        "max_value": state.attributes.get("max", 32),
                    }

        return None

    def _find_control_by_integration(
        self, energy_sensor: str, power_sensor: Optional[str] = None
    ) -> Optional[Dict[str, Any]]:
        """Find control method based on integration-specific patterns.

        Supports:
        - KEBA: keba.set_current service
        - go-eCharger: number.*_amp_limit or service
        - Easee: easee.set_charger_max_limit
        - Shelly: switch.* entities
        - ESPHome: switch.* entities

        Args:
            energy_sensor: Energy sensor entity ID
            power_sensor: Power sensor entity ID (optional)

        Returns:
            Control config dict or None
        """
        sensor_lower = energy_sensor.lower()
        power_lower = power_sensor.lower() if power_sensor else ""

        # KEBA P30 / KeContact
        if "keba" in sensor_lower or "keba" in power_lower:
            # KEBA uses keba.set_current service
            # KEBA minimum current is 6A, to stop use keba.stop
            # Need to find the KEBA entity for service target
            base_name = self._extract_base_name(energy_sensor)
            all_entities = self.get_all_entities()

            # Look for KEBA sensor to use as target
            for entity in all_entities:
                if entity.startswith("sensor.") and "keba" in entity.lower():
                    return {
                        "type": "service",
                        "service": "keba.set_current",
                        "param": "current",
                        "target_entity": entity,
                        "shed_value": 6,  # KEBA minimum is 6A (use keba.stop for 0)
                        "restore_value": 16,  # Default 16A
                    }

            # Fallback: try number entity for current
            for entity in all_entities:
                if entity.startswith("number.") and "keba" in entity.lower() and "current" in entity.lower():
                    state = self.hass.states.get(entity)
                    if state and state.state not in ("unavailable", "unknown"):
                        try:
                            original_value = finite_float(state.state)
                        except (ValueError, TypeError):
                            original_value = 16

                        return {
                            "type": "current",
                            "entity": entity,
                            "original_value": original_value,
                            "min_value": 0,
                            "max_value": state.attributes.get("max", 32),
                        }

        # go-eCharger
        if "go_e" in sensor_lower or "goe" in sensor_lower or "go-e" in sensor_lower:
            all_entities = self.get_all_entities()
            for entity in all_entities:
                if entity.startswith("number.") and ("go_e" in entity.lower() or "goe" in entity.lower()):
                    if "amp" in entity.lower() or "current" in entity.lower():
                        state = self.hass.states.get(entity)
                        if state and state.state not in ("unavailable", "unknown"):
                            try:
                                original_value = finite_float(state.state)
                            except (ValueError, TypeError):
                                original_value = 16

                            return {
                                "type": "current",
                                "entity": entity,
                                "original_value": original_value,
                                "min_value": 0,
                                "max_value": state.attributes.get("max", 32),
                            }

        # Easee charger
        if "easee" in sensor_lower or "easee" in power_lower:
            return {
                "type": "service",
                "service": "easee.set_charger_max_limit",
                "param": "current",
                "shed_value": 0,
                "restore_value": 16,
            }

        # Shelly devices - look for switch
        if "shelly" in sensor_lower or "shelly" in power_lower:
            base_name = self._extract_base_name(energy_sensor)
            all_entities = self.get_all_entities()

            # Shelly typically has switch entities — but also settings ones
            # (auto-on/auto-off timers, LED mode). (#781) Skip those. And a
            # Shelly Pro is the multi-channel case _control_name_matches
            # exists for: ``_names_match`` used to strip the digits and hand
            # channel 1 its neighbour's relay.
            boundary: Optional[str] = None
            for entity in all_entities:
                if (
                    not entity.startswith("switch.")
                    or "shelly" not in entity.lower()
                    or self.is_not_a_control(entity)
                ):
                    continue
                candidate = self._extract_base_name(entity)
                if not self._control_name_matches(base_name, candidate):
                    continue
                state = self.hass.states.get(entity)
                if not state or state.state in ("unavailable", "unknown"):
                    continue
                if candidate == base_name:
                    return {"type": "switch", "entity": entity}
                if boundary is None:
                    boundary = entity
            if boundary is not None:
                return {"type": "switch", "entity": boundary}

        # ESPHome devices
        if "esphome" in sensor_lower:
            base_name = self._extract_base_name(energy_sensor)
            all_entities = self.get_all_entities()

            # (#781) Every ESPHome node publishes a ``restart`` switch, and
            # many publish more config toggles. They are not the load. Nor is
            # ``pump_10`` a match for ``pump_1`` — see _control_name_matches.
            boundary: Optional[str] = None
            for entity in all_entities:
                if not entity.startswith("switch.") or self.is_not_a_control(entity):
                    continue
                candidate = self._extract_base_name(entity)
                if not self._control_name_matches(base_name, candidate):
                    continue
                state = self.hass.states.get(entity)
                if not state or state.state in ("unavailable", "unknown"):
                    continue
                if candidate == base_name:
                    return {"type": "switch", "entity": entity}
                if boundary is None:
                    boundary = entity
            if boundary is not None:
                return {"type": "switch", "entity": boundary}

        return None

    def _extract_base_name(self, entity_id: str) -> str:
        """Extract base name from entity ID for matching."""
        # Remove domain (sensor., switch., etc.)
        if "." in entity_id:
            name = entity_id.split(".", 1)[1]
        else:
            name = entity_id

        # Remove common suffixes
        suffixes_to_remove = [
            "_switch", "_power", "_energy", "_current",
            "_voltage", "_temperature", "_status"
        ]

        for suffix in suffixes_to_remove:
            if name.endswith(suffix):
                name = name[:-len(suffix)]
                break

        return name

    def _get_device_power_rating(self, power_entity: Optional[str]) -> float:
        """Get current power consumption of device."""
        if not power_entity:
            return 0.0
        state = self.hass.states.get(power_entity)
        if state and state.state not in ("unknown", "unavailable"):
            try:
                return finite_float(state.state)
            except (ValueError, TypeError):
                pass
        return 0.0

    def _is_device_available(self, switch_entity: Optional[str], power_entity: Optional[str]) -> bool:
        """Check if device is currently available.

        For devices with switch_entity = None (e.g., service-based EV charger),
        availability is based on power_entity only.
        For devices with power_entity = None, availability is based on switch_entity only.
        """
        # Handle None power_entity
        if power_entity:
            power_state = self.hass.states.get(power_entity)
            power_available = power_state and power_state.state not in ("unknown", "unavailable")
        else:
            power_available = True  # No power sensor, assume available

        # If no switch entity (service-based control), only check power entity
        if switch_entity is None:
            return power_available

        switch_state = self.hass.states.get(switch_entity)
        switch_available = switch_state and switch_state.state not in ("unknown", "unavailable")

        # If no power entity, only check switch
        if power_entity is None:
            return switch_available

        return switch_available and power_available

    def get_device_current_state(self, device_info: Dict) -> Dict:
        """Get current state of a device.

        For devices with switch_entity = None (e.g., service-based EV charger),
        the 'is_on' state is determined by whether power consumption > 0.

        (#745) This is the CONTROL-side on/off predicate (load-management reads
        it to shed/restore). The DISPLAY-side twin is the module-level
        :func:`resolve_load_is_on` (the card payload). Both read the switch
        first; they differ only in the fallback for an unreadable switch —
        control fails safe to OFF here (a switch present but not ``on`` is not
        treated as on regardless of power), display falls back to observed
        power. Keep the two in step: a change to how a switch's state maps to
        on/off belongs in both.
        """
        switch_entity = device_info.get("switch_entity")  # May be None for service-based devices
        power_entity = device_info.get("power_entity")

        power_state = self.hass.states.get(power_entity) if power_entity else None

        is_on = False
        current_power = 0.0
        # (#896) Whether that 0 came from a meter or from the absence of one.
        # An energy-only load (a switch and a kWh counter, no power entity)
        # reads 0 here whatever it draws; the shed plan needs to know the
        # difference between "measured idle" and "nobody is measuring".
        power_known = False

        # Get current power first (needed for is_on fallback)
        if power_state and power_state.state not in ("unknown", "unavailable"):
            try:
                current_power = finite_float(power_state.state)
                power_known = True
            except (ValueError, TypeError):
                pass

        # Determine is_on state
        if switch_entity:
            # (#880) A watt setpoint answers with its VALUE, not with "on".
            # Reading "3200" as not-on made a running AC-THOR invisible to
            # _shed_plan: never a candidate, its draw counted as uncontrolled,
            # and the setpoint shed branch below unreachable by construction.
            # Same predicate the DISPLAY twin uses (resolve_load_is_on) — the
            # two differ only in the fallback for an unreadable control, and
            # that difference must not extend to which domains they can read.
            _running = setpoint_is_running(self.hass, switch_entity)
            if _running is not None:
                is_on = _running
            else:
                # Normal device with switch entity
                switch_state = self.hass.states.get(switch_entity)
                if switch_state and switch_state.state:
                    state_lower = switch_state.state.lower() if isinstance(switch_state.state, str) else str(switch_state.state).lower()
                    if state_lower in ("on", "true", "1"):
                        is_on = True
        else:
            # Service-based device (no switch entity) - infer is_on from power
            # If power > 0, device is on
            is_on = current_power > 0

        # Get the most recent last_updated timestamp
        last_updated = None
        timestamps = []
        if switch_entity:
            switch_state = self.hass.states.get(switch_entity)
            if switch_state and switch_state.last_updated:
                timestamps.append(switch_state.last_updated)
        if power_state and power_state.last_updated:
            timestamps.append(power_state.last_updated)
        if timestamps:
            last_updated = max(timestamps)

        return {
            "is_on": is_on,
            "current_power": current_power,
            "power_known": power_known,
            "is_available": self._is_device_available(switch_entity, power_entity),
            "last_updated": last_updated
        }

    async def turn_off_device(self, device_info: Dict) -> bool:
        """Turn off a device."""
        switch_entity = device_info.get("switch_entity")
        if not switch_entity:
            _LOGGER.warning("Cannot turn off device: no switch_entity configured")
            return False

        domain = switch_entity.split(".")[0]

        try:
            await self.hass.services.async_call(
                domain, "turn_off", {"entity_id": switch_entity}
            )
            _LOGGER.info(f"Turned off device: {switch_entity}")
            return True
        except Exception as e:
            _LOGGER.error(f"Failed to turn off {switch_entity}: {e}")
            return False

    async def turn_on_device(self, device_info: Dict) -> bool:
        """Turn on a device."""
        switch_entity = device_info.get("switch_entity")
        if not switch_entity:
            _LOGGER.warning("Cannot turn on device: no switch_entity configured")
            return False

        domain = switch_entity.split(".")[0]

        try:
            await self.hass.services.async_call(
                domain, "turn_on", {"entity_id": switch_entity}
            )
            _LOGGER.info(f"Turned on device: {switch_entity}")
            return True
        except Exception as e:
            _LOGGER.error(f"Failed to turn on {switch_entity}: {e}")
            return False