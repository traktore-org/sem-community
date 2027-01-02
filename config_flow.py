"""Config flow for Solar Energy Management integration."""

from __future__ import annotations

import logging
from collections.abc import Mapping, Callable
from typing import Any, Dict, TYPE_CHECKING, cast

import voluptuous as vol
from homeassistant.helpers import selector
from homeassistant.core import callback

from homeassistant import config_entries
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import section

from .unit_ids import CHARGERS, HEAT_PUMPS, next_unit_id, used_unit_ids  # (#1421)
from .utils.own_entity import is_sem_entity  # (#1103)
from .utils.device_names import (  # (#1053)
    HEAT_PUMP_DEFAULT, charger_display_name, device_display_name,
)

if TYPE_CHECKING:
    from homeassistant.core import State
    from .setup_check import SetupCheck
    from homeassistant.helpers.selector import NumberSelector
    from .hardware_detection import EVChargerDetector
    from homeassistant.config_entries import ConfigFlowResult


def _flow_text(flow: SolarEnergyManagementConfigFlow | OptionsFlowHandler, key: str, default: str, **kwargs: int | str) -> str:
    """(#1053) A flow label in Home Assistant's language, from the shared
    translation file; English when the language or key is unknown."""
    from .utils.translate import get_text
    hass = getattr(flow, "hass", None)
    if hass is None or getattr(hass, "config", None) is None:
        try:
            return default.format(**kwargs)
        except (KeyError, IndexError, ValueError):
            return default
    return get_text(hass, key, default, **kwargs)
from .consts.devices import CONTACT_VALUE_SERVICES, SG_READY_CONTACT_DOMAINS
from .consts.core import DEFAULT_SHED_SIGNAL_LIMIT, OWNER_VALUE_FACTORY
from .const import (
    DOMAIN,
    DEFAULT_PHASE_GUARD_TOPOLOGY,
    DEFAULT_UPDATE_INTERVAL,
    DEFAULT_BATTERY_PRIORITY_SOC,
    DEFAULT_BATTERY_BUFFER_SOC,
    DEFAULT_BATTERY_AUTO_START_SOC,
    DEFAULT_MIN_SOLAR_POWER,
    DEFAULT_DAILY_EV_TARGET,
    DEFAULT_BATTERY_ASSIST_MAX_POWER,
    DEFAULT_BATTERY_ASSIST_MIN_SURPLUS,
    DEFAULT_BATTERY_CAPACITY_KWH,
    DEFAULT_BATTERY_DISCHARGE_PROTECTION_ENABLED,
    DEFAULT_ELECTRICITY_IMPORT_RATE,
    DEFAULT_BATTERY_MAX_DISCHARGE_POWER,
    DEFAULT_PREFER_HARDWARE_ENERGY,
    DEFAULT_ENERGY_SOURCE_AUTO,
    DEFAULT_TARGET_PEAK_LIMIT,
    DEFAULT_WARNING_PEAK_LEVEL,
    DEFAULT_EMERGENCY_PEAK_LEVEL,
    DEFAULT_LOAD_MANAGEMENT_ENABLED,
    DEFAULT_OBSERVER_MODE,
    MIN_PEAK_LIMIT_KW,
    MAX_PEAK_LIMIT_KW,
    PEAK_LIMIT_STEP_KW,
    DEFAULT_PEAK_LIMIT_UNLIMITED,
)
from .consts.bounds import BOUNDS, bounds_selector
from .tariff.value_layer import (
    DEFAULT_EXPORT_VALUE_THRESHOLD, FEE_MODELS, PRESETS, PRICE_BASES,
    VALUE_DEFAULTS, apply_value_preset, basis_contradiction, known_fee_model,
)
from .coordinator.ev_taper_detector import resolve_charge_efficiency
from .coordinator.units import energy_state_to_kwh, normalize_unit
from .coordinator.install_modules import has_managed_charger
from .coordinator.battery_controls import (
    BATTERY_SLOT_UNITS_KEY, captured_battery_control_slugs, lists_in_current_order,
)
from .ha_energy_reader import (
    battery_units, read_energy_dashboard_config, EnergyDashboardConfig,
    one_battery_soc,
)
from .setup_check import (
    ASK_GUESSED, ASK_MISSING, answer_updates, build_setup_check, fmt_w,
)
from .hardware_detection import (
    CHARGER_ENTITY_KEYS,
    EV_REQUIRED_SENSORS,
    HardwareDetector,
    charger_entity_ids,
    charger_is_complete,
    discover_ev_charger_from_registry,
    discover_inverter_from_registry,
    power_sensor_ids,
)
from .coordinator.units import finite_float

_LOGGER = logging.getLogger(__name__)

# #735 — ``ev_charger_efficiency`` is stored as the fraction the taper
# detector books with (0.5–1.0), but a percentage is what a charger's
# datasheet quotes and what the user is thinking in. The dialog is the only
# place the two units meet, so the conversion lives here and nowhere else.


def _efficiency_as_percent(stored: Any) -> int:
    """Stored fraction → the whole percent the dialog shows.

    Runs the value through the detector's resolver first, so a figure the
    booking is already ignoring (a hand-edited ``92``, a stray ``3.0``) is
    displayed as the default rather than as a number outside the box's own
    range — which HA refuses to submit, wedging the whole dialog.

    Round-trips exactly for anything the form itself wrote (whole percent →
    multiples of 0.01). A hand-edited 0.785 shows as 78 % and saves back as
    0.78: the field's resolution is one point, so sub-point precision cannot
    survive a visit to the dialog. Bounded and one-way.
    """
    return round(resolve_charge_efficiency(stored) * 100)


def _efficiency_from_percent(percent: Any) -> float:
    """The dialog's whole percent → the fraction the detector reads.

    Re-validating after the divide is not belt-and-braces: the step is also
    reachable from a raw ``config_entries/options/flow`` POST, which is not
    bound by the selector's 50–100 range.
    """
    try:
        fraction = float(percent) / 100.0
    except (TypeError, ValueError):
        return resolve_charge_efficiency(None)
    return resolve_charge_efficiency(fraction)


def _clearable_keys(schema: Any) -> set[str]:
    """The fields a form lets the user leave EMPTY.

    ``vol.Optional(key, description={"suggested_value": …})`` with no
    ``default`` is exactly HA's "may be absent": the marker only *suggests*
    a value, so an emptied field comes back as a MISSING key rather than an
    empty string. An Optional that carries a ``default`` is always filled in
    by validation, so it is never ambiguous and never clearable.
    """
    inner = getattr(schema, "schema", None)
    if not isinstance(inner, dict):
        return set()
    return {
        str(marker.schema)
        for marker in inner
        if isinstance(marker, vol.Optional)
        and getattr(marker, "default", vol.UNDEFINED) is vol.UNDEFINED
    }


def _parse_service_data(raw: Any) -> dict[str, Any] | None:
    """#801: service data is stored as a JSON string in the flow.

    Returns the dict, {} for empty, None for invalid — the caller turns
    None into a form error instead of shipping an unusable payload.
    """
    if isinstance(raw, dict):
        return raw
    text = str(raw or "").strip()
    if not text:
        return {}
    try:
        import json
        parsed = json.loads(text)
    except Exception:  # noqa: BLE001 — invalid JSON is the error case
        return None
    return parsed if isinstance(parsed, dict) else None



def _heat_pump_hits_security(hass: Any, user_input: dict[str, Any]) -> bool:
    """(#1443) Do the heat pump's relay entities or its SG-Ready service name
    a security device (camera, alarm panel, siren, lock)? SEM never switches
    one, so the form says so instead of saving it."""
    from .features.load_device_discovery import (
        is_security_entity, is_security_service,
    )
    return (hass is not None and any(
        is_security_entity(hass, user_input.get(key), chosen=True)
        for key in ("heat_pump_relay1_entity", "heat_pump_relay2_entity")
    )) or is_security_service(user_input.get("heat_pump_sg_ready_service"))

def _contact_values_missing(get: Callable[..., Any]) -> bool:
    """#801: a contact pointing at a VALUE entity (text/number/select) needs
    BOTH an ON and an OFF value.

    Without them SEM has nothing to write, so the contact would sit in the
    config looking configured and never move the pump — the silent
    half-configuration the #437 relay rule already refuses for relays.
    """
    for idx in (1, 2):
        eid = str(get(f"heat_pump_relay{idx}_entity") or "").strip()
        if not eid or eid.split(".", 1)[0] not in CONTACT_VALUE_SERVICES:
            continue
        on = str(get(f"heat_pump_relay{idx}_on_value") or "").strip()
        off = str(get(f"heat_pump_relay{idx}_off_value") or "").strip()
        if not on or not off:
            return True
    return False


def _running_coordinator(entry: Any) -> Any:
    """(#1523) The coordinator of a running SEM entry, else ``None``.

    It lives in ``entry.runtime_data``. An entry that is not loaded has
    none, and one whose setup failed late may still hold the one it gave
    up: both read as "SEM is not running".
    """
    if getattr(entry, "state", None) is not config_entries.ConfigEntryState.LOADED:
        return None
    return getattr(entry, "runtime_data", None)


def _draft_list(flow: Any, key: str) -> list[Any]:
    """Working copy of a list-valued option — draft first, saved second (#990).

    ``flow._data`` is the DRAFT this dialog is building; ``entry.options`` is
    what is already saved. Resolving the two with ``draft or saved`` cannot
    tell *"the flow has not touched the list"* from *"the user just emptied
    it"* — an empty list is falsy, so both fall the same way and the saved
    copy wins. That collapses the one state removal exists to produce: pop
    the LAST additional heat pump and the very next read hands the row
    straight back (@RienduPre, #990 — Remove was accepted and the pump stayed
    on the menu; adding afterwards then resurrected it as a phantom sibling).

    Key PRESENCE is the only thing that separates the two, so that is what
    this tests. Same distinction as ``_merge_form_input``'s cleared-field
    rule one level up: silence and emptiness are different answers.

    The ROWS are copied too, not just the list. ``entry.options`` is a
    read-only mapping at the top level and wide open one level down, so a
    step that merges a form into ``rows[0]`` was writing through to the
    stored dict — and ``full_config = {**entry.data, **entry.options}``
    shares those same row objects with the LIVE coordinator. Editing page
    one and then closing the dialog changed the running charger with no
    save. Every caller re-stores the list into ``flow._data``, so nobody
    needs the identity.
    """
    raw = flow._data[key] if key in flow._data else flow.config_entry.options.get(key)
    return [dict(row) if isinstance(row, dict) else row for row in (raw or [])]


def _new_unit_id(flow: Any, kind: str, draft: list[Any],
                 start: int | None = None) -> str:
    """(#1421) A new charger's or heat pump's id: not in this dialog's
    draft, and no id the kind ever had (``unit_ids.used_unit_ids``)."""
    used = {str(r.get("id")) for r in draft or [] if isinstance(r, dict) and r.get("id")}
    used |= used_unit_ids(getattr(flow, "config_entry", None), kind)
    return next_unit_id(kind, used, start)


def _first_charger_id(flow: Any) -> str:
    """(#1421) The id the first charger page saves when no list exists.
    Before charger refs, an empty list is a save setup builds its flat-key
    charger from, as ``ev_charger`` — this same charger, built or not this
    run. Once refs exist, an empty list means the last charger was removed,
    and this one is new."""
    from .charger_refs import REFS_KEY

    entry = getattr(flow, "config_entry", None)
    options = getattr(entry, "options", None)
    if not isinstance(options, Mapping) or REFS_KEY not in options:
        return "ev_charger"
    return _new_unit_id(flow, CHARGERS, [])


def _suggest_discovered(saved: dict[str, Any], discovered: dict[str, Any], key: str) -> Any | None:
    """Offer a detected entity only where the user never answered (#990).

    ``saved.get(k) or discovered.get(k)`` is ``_draft_list``'s bug on a
    scalar. A cleared optional field is stored as an explicit ``None``
    (``_merge_form_input``, #690) — so on the one install that deliberately
    DELETED the auto-detected sensor, the ``or`` reads that deletion as
    "nobody said", re-suggests the entity, HA pre-fills the field with it,
    and the next Submit silently re-adopts what the user just took out.
    Presence of the key is the difference between silence and an answer.
    """
    if key in saved:
        return saved[key] or None
    return discovered.get(key) or None


#: (#1054 review) Wiring the crawler found that no charger form shows. Each
#: group belongs to the control named first: it is saved with the charger
#: only while the submitted form still carries that same control, so a user
#: who picks another service or another box never inherits stale wiring.
_HIDDEN_CHARGER_WIRING: tuple[Any, ...] = (
    ("ev_charger_service", ("ev_service_param_name", "ev_charger_service_data",
                            "ev_service_device_id")),
    ("ev_charging_power_sensor", ("ev_start_service", "ev_start_service_data",
                                  "ev_stop_service", "ev_stop_service_data",
                                  "ev_session_energy_sensor",
                                  "ev_total_energy_sensor",
                                  "ev_charger_needs_cycle")),
)


def _carry_hidden_wiring(discovered: dict[str, Any], submitted: dict[str, Any], target: dict[str, Any]) -> None:
    """Copy the crawler's hidden wiring into ``target`` (the saved charger)
    where the user kept the control it belongs to. A key the form DID show
    is the user's and is never overwritten."""
    if not discovered:
        return
    for anchor, keys in _HIDDEN_CHARGER_WIRING:
        want = discovered.get(anchor)
        if not want or submitted.get(anchor, target.get(anchor)) != want:
            continue
        for k in keys:
            if k in submitted or discovered.get(k) in (None, ""):
                continue
            target[k] = discovered[k]


#: the charger fields the Reconfigure page offers
_RECONFIGURE_CHARGER_KEYS = (
    "ev_connected_sensor", "ev_charging_sensor", "ev_charging_power_sensor",
    "ev_charger_service", "ev_charger_service_entity_id", "ev_total_energy_sensor",
)


def _stale_service_wiring(before: dict[str, Any], submitted: dict[str, Any]) -> tuple[Any, ...]:
    """The field name, service data and box name of a service the user
    CHANGED: they belong to the service it replaced."""
    if "ev_charger_service" not in submitted:
        return ()
    if (submitted.get("ev_charger_service") or "") == (before.get("ev_charger_service") or ""):
        return ()
    return cast("tuple[Any, ...]", _HIDDEN_CHARGER_WIRING[0][1])


def _drop_stale_service_wiring(before: dict[str, Any], submitted: dict[str, Any], target: dict[str, Any]) -> None:
    """Edit: a service the user CHANGED takes no field names or box name
    from the one it replaced."""
    for k in _stale_service_wiring(before, submitted):
        target.pop(k, None)


def _unsaved_off_peak_shown(config: dict[str, Any]) -> Any:
    """(#1040/#1122) What the Tariff page shows for an off-peak rate never
    saved: the import rate, one price, as the backend reads it. ``None``
    when an off-peak (or legacy night) rate is saved. The page shows it and
    the submit drops it unedited, so both read this one helper."""
    if config.get("electricity_off_peak_rate") is not None \
            or config.get("electricity_nt_rate") is not None:
        return None
    v = config.get("electricity_import_rate")
    return DEFAULT_ELECTRICITY_IMPORT_RATE if v is None else v


# (#1321) Per-charger values the card must tell from the factory default: the flag
# `<key>_by_owner` marks one the owner typed (number.py reads it). The form always
# submits the field, so only a value that differs from what was stored (or the
# factory 40 kWh when nothing was) counts as typed. One map with number.py (#1455).
_OWNER_VALUE_FACTORY = OWNER_VALUE_FACTORY


def _mark_owner_values(before: dict[str, Any], user_input: dict[str, Any], charger: dict[str, Any]) -> None:
    """Set `<key>_by_owner` on `charger` for a capacity the owner changed."""
    for key, factory in _OWNER_VALUE_FACTORY.items():
        flag = f"{key}_by_owner"
        if key not in user_input:
            # a cleared field is merged in as None: nothing typed any more, so no owner flag
            if key in charger and charger[key] is None:
                charger.pop(flag, None)
            continue
        if before.get(flag) or user_input[key] != before.get(key, factory):
            charger[flag] = True
        elif flag in before:
            charger[flag] = before[flag]


def _phase_switch_values_misfit(hass: Any, before: dict[str, Any], after: dict[str, Any]) -> bool:
    """(#1412) True when a 1-phase or 3-phase value this form CHANGES does
    not fit the number entity it is written to.

    An install had 1000 and 4000 saved for a number that runs from 0 to 32,
    so no phase switch could ever be written. The check is the one the
    dashboard's save uses too (``changed_switch_values_problem``): only a
    value that differs from the stored one is judged, so an old misfit does
    not hold up the edit of another field, and an entity without a real
    range is not judged. The running check is ``_phase_switch_tick``.
    """
    from .coordinator.ev_phases import changed_switch_values_problem

    states = getattr(hass, "states", None)
    if states is None:
        return False
    return bool(changed_switch_values_problem(states.get, before, after))


def _merge_form_input(flow: Any, target: dict[str, Any], user_input: dict[str, Any]) -> None:
    """Merge a submitted form into ``target``, honouring CLEARED fields.

    ``target.update(user_input)`` — what every step used to do — cannot tell
    "the user left this alone" from "the user emptied it", because HA drops
    an emptied optional field out of ``user_input`` altogether. The result
    is a config key that can be re-pointed but never taken back: a wrong
    auto-detected ``ev_start_stop_entity`` (#627's symptom), a mis-picked
    ``phase_guard_*`` sensor, a heat-pump relay on the wrong switch. The
    only recorded cure was deleting the integration.

    The missing input is *which fields this page offered* — and HA keeps it:
    ``flow.cur_step`` is the form it just showed, schema included. So the
    page itself decides what may be cleared, and no hand-written key list
    can drift away from the fields on screen.

    A cleared field is written as ``None``, not deleted. The runtime config
    is ``{**entry.data, **entry.options}`` and the options flow replaces
    options wholesale (#690), so deleting the key merely un-covers whatever
    initial setup wrote into ``entry.data`` and the cleared value returns.
    ``None`` is also the house spelling of "not set" — the v8→v9 migration
    seeds ``vehicle_min_current: None`` — and every consumer of these keys
    reads them for truth or with a falsy fallback.

    With no shown form to consult (a direct handler call), this degrades to
    a plain update: nothing to clear against.
    """
    cur_step = getattr(flow, "cur_step", None) or {}
    for key in _clearable_keys(cur_step.get("data_schema")):
        if key not in user_input:
            target[key] = None
    target.update(user_input)


def _charger_field(marker: Any, has_charger: bool, saved: dict[str, Any]) -> Any:
    """(#990) A required charger field, as a page should ask it.

    With a charger it stays as written. A home with no charger cannot fill
    it, and Home Assistant will not submit a page with a required field
    empty — so there it is optional: a suggestion, never ``default=""``
    (HA rejects "" as an entity id).
    """
    if has_charger:
        return marker
    key = str(marker.schema)
    return vol.Optional(key, description={"suggested_value": saved.get(key) or None})


# Every per-charger key that names an ENTITY, i.e. that says something about
# the physical box rather than about the car or about how to talk to it.
# Service names are deliberately absent: two KEBAs both answer to
# ``keba.set_current``, so a service is not an identity. Pinned against
# ``hardware_detection`` by tests/test_ev_charger_post_install_surface.py, so
# a brand that starts reporting a new entity key cannot quietly slip out of
# the comparison below.
#: (#1054 follow-up) ONE fingerprint, kept in ``hardware_detection`` so the
#: set_option merge reads the same keys this flow does.
_CHARGER_ENTITY_KEYS = CHARGER_ENTITY_KEYS


def _charger_entities(charger: Any) -> set[str]:
    """The entities a charger config points at — its fingerprint."""
    return charger_entity_ids(charger)


_SETUP_WORDS_EN = {
    "none": "not found",
    "why_guessed": "Your Energy dashboard has no grid power sensor, so SEM guessed one.",
}


async def _setup_words(hass: HomeAssistant) -> dict[str, str]:
    """(#1213) The words inside the setup numbers, in the user's language.
    Kept as selector options because a form description can only hold
    placeholders, and HA translates selector options for us."""
    words = dict(_SETUP_WORDS_EN)
    try:
        from homeassistant.helpers.translation import async_get_translations
        got = await async_get_translations(
            hass, hass.config.language, "selector", {DOMAIN})
        pre = f"component.{DOMAIN}.selector.setup_words.options."
        for key in words:
            words[key] = got.get(pre + key) or words[key]
    except Exception:  # noqa: BLE001 — English beats an empty screen
        pass
    return words


_OPTION_NOTE_EN = "not an option of this entity"


async def _option_note(hass: HomeAssistant | None) -> str:
    """(#1572) The short mark on a saved value its entity no longer lists,
    in the user's language (selector options carry the translation)."""
    if hass is None:
        return _OPTION_NOTE_EN
    try:
        from homeassistant.helpers.translation import async_get_translations
        got = await async_get_translations(
            hass, hass.config.language, "selector", {DOMAIN})
        key = f"component.{DOMAIN}.selector.option_note.options.gone"
        return str(got.get(key) or _OPTION_NOTE_EN)
    except Exception:  # noqa: BLE001 — English beats an empty screen
        return _OPTION_NOTE_EN


def _option_text(value: Any, *, zero_unset: bool = False) -> str | None:
    """(#1572) A stored option as the page can show it: a number stored for
    a phase or contact value made the page refuse every save.

    zero_unset: a charger reads a stored 0 or False as "no value" (and
    "0" as text as a value), so the page leaves such a field empty. A heat
    pump contact reads 0 as "0", so there it is shown."""
    if value is None:
        return None
    if zero_unset and not isinstance(value, str) and not value:
        return None
    return str(value)


def _listed_options(hass: HomeAssistant | None, entity_id: Any) -> list[str]:
    """(#1572) The options a select entity lists now; [] when it lists none
    (not loaded, unavailable, not a select)."""
    if hass is None or not entity_id:
        return []
    state = hass.states.get(str(entity_id))
    listed = state.attributes.get("options") if state else None
    if not isinstance(listed, (list, tuple)):
        return []
    return [str(o) for o in listed]


def _option_field(
    hass: HomeAssistant | None, entity_id: Any, current: Any, note: str,
) -> selector.TextSelector | selector.SelectSelector:
    """(#1572) A setting that holds one option of a select entity: that
    entity's own options as a list. A saved value the entity does not list
    stays in the list, marked (a typed value is allowed, so a save never
    drops it). With no list to show, the free text it always was."""
    listed = _listed_options(hass, entity_id)
    if not listed:
        return selector.TextSelector()
    options = [selector.SelectOptionDict(value=o, label=o) for o in listed]
    # the value as it is stored: " Eco " is not "Eco" for the entity either
    cur = str(current) if current is not None else ""
    if cur.strip() and cur not in listed:
        options.append(selector.SelectOptionDict(value=cur, label=f"{cur} ({note})"))
    return selector.SelectSelector(selector.SelectSelectorConfig(
        options=options, custom_value=True,
        mode=selector.SelectSelectorMode.DROPDOWN))


def _power_sensor_selector(hass: HomeAssistant | None) -> selector.EntitySelector:
    """(#1054 follow-up) The picker for a POWER sensor offers what the
    crawler reads as power — device_class ``power``, or a unit in W/kW when
    the integration set no class (go-e's ``p_all``). ``device_class="power"``
    alone hid that sensor from every power picker. With nothing to list
    (no hass, an empty registry) the class filter stands as before."""
    ids = power_sensor_ids(hass) if hass is not None else []
    if ids:
        return selector.EntitySelector(
            selector.EntitySelectorConfig(domain="sensor", include_entities=ids))
    return selector.EntitySelector(
        selector.EntitySelectorConfig(domain="sensor", device_class="power"))


def _charger_already_installed(discovery: dict[str, Any], installed: Any) -> bool:
    """Is this discovery a box the user already has?

    Compared by ENTITY OVERLAP. The dedup this replaces compared
    ``_device_id`` — a key ``hardware_detection`` puts on a *discovery* and
    that nothing ever writes onto the *stored* charger. So the set of
    already-known ids was always empty, every discovery always looked new,
    and the values offered for charger #2 were charger #1's own config: its
    sensors and its ``ev_charger_service``. Accept the suggestions and SEM
    drives the first box twice while the second one never moves.

    Entities are the right key because they are what actually gets stored,
    for every charger — including charger #0, which the initial setup flow
    creates and which can never carry a ``_device_id``, and including one
    that was configured by hand.
    """
    mine = _charger_entities(discovery)
    if not mine:
        return False
    return any(mine & _charger_entities(c) for c in (installed or []))


#: (#848) Per-spec STABLE keys — an integration's ``translation_key`` /
#: ``unique_id`` suffix never localises and survives renames, unlike the
#: entity_id the glob fallback below matches. Grounded live on huawei_solar
#: (a German install: ``sensor.batterien_akkukapazitat`` carries
#: ``tk=storage_rated_capacity``).
_SPEC_REGISTRY_KEYS: Dict[str, tuple[Any, ...]] = {
    "battery_capacity_kwh": (
        "storage_rated_capacity", "battery_capacity", "usable_capacity",
        "rated_capacity",
    ),
    "system_size_kwp": ("rated_power", "nominal_power"),
    "battery_max_discharge_power": (
        "storage_maximum_discharging_power", "max_discharge_power",
        "max_discharging_power",
    ),
}


#: (#915) role in the mined roster -> the spec this flow fills from it. Only
#: read-side specs: a spec is a NUMBER SEM reads once, never a control it
#: writes, so a wrong guess costs a wrong capacity figure the user can see
#: and correct — not a wrong register write.
_ROSTER_SPEC_ROLES: Dict[str, str] = {
    "battery_capacity_kwh": "battery_capacity_spec",
    "system_size_kwp": "system_size_spec",
    "battery_max_discharge_power": "battery_discharge_limit",
}


def _spec_exact_only(spec: str, platform: str) -> tuple[Any, ...]:
    """Which of this spec's keys may be matched by translation_key ONLY."""
    role = _ROSTER_SPEC_ROLES.get(spec)
    if not role or not platform:
        return ()
    try:
        from .hardware_detection import roster_role_vocab
        return tuple(roster_role_vocab(platform, role).get("exact_only", ()))
    except Exception:  # noqa: BLE001
        return ()


def _spec_matches(entry: Any, spec: str, platform: str) -> str | None:
    """Does this registry entry carry one of ``spec``'s keys? The single
    matcher in ``hardware_detection``, with the roster's exact_only set —
    including for keys that were hand-written before the roster existed."""
    try:
        from .hardware_detection import _entry_matches_declared
        return _entry_matches_declared(
            entry, _spec_keys(spec, platform), _spec_exact_only(spec, platform))
    except Exception:  # noqa: BLE001
        return None


def _spec_keys(spec: str, platform: str) -> tuple[Any, ...]:
    """The entity keys that identify ``spec`` on ``platform``.

    Hand-written keys FIRST and always — they were harvested from real
    installs and one of them (Huawei's ``storage_rated_capacity``) has since
    been renamed upstream to ``rated_ess_capacity``. Mined keys are ADDITIVE
    ALIASES appended after: a published vocabulary is the current truth, a
    harvested one is the truth some user's box still runs. Replacing rather
    than appending would have broken that install.
    """
    keys = tuple(_SPEC_REGISTRY_KEYS.get(spec, ()))
    role = _ROSTER_SPEC_ROLES.get(spec)
    if not role or not platform:
        return keys
    try:
        from .hardware_detection import roster_role_vocab
        vocab = roster_role_vocab(platform, role)
    except Exception:  # noqa: BLE001 — a prior is never load-bearing
        return keys
    # (06.09 audit) an exact_only mined key is a suffix of a longer key the
    # same brand declares; matched by unique_id suffix it picks the wrong
    # entity, so it is not an alias this suffix-matching consumer may use
    exact_only = set(vocab.get("exact_only", ()))
    return keys + tuple(k for k in vocab["keys"]
                        if k not in keys and k not in exact_only)


def _suggest_select_from_roster(hass: HomeAssistant, platform: str,
                                role: str) -> str | None:
    """(#915) A select entity identified by the options its own integration
    declares, for every mined brand.

    ``_suggest_select_with_options`` already does this — it is how #827 finds
    the Deye work-mode selector and #845 the Huawei one, "whatever the
    integration named the entity". Both vocabularies are hand-written, which
    means the trick only ever worked for two brands. The roster supplies the
    other three hundred; the matcher, its three-label guard and its live
    intersection are unchanged.
    """
    if not platform:
        return None
    try:
        from .consts import integration_roster as _r
        body = ((getattr(_r, "ROLE_VOCAB", {}) or {}).get(platform) or {}).get(role)
    except Exception:  # noqa: BLE001
        return None
    labels = tuple(body.get("options", ())) if body else ()
    if len(labels) < 3:
        return None
    return _suggest_select_with_options(hass, list(labels))


def _spec_from_registry(hass: HomeAssistant, registry: Any = None) -> Dict[str, str]:
    """(#848) entity_id per spec, found by translation_key / unique_id
    suffix in the entity registry — the language-proof half of the ladder.
    Returns only the entity ids; the caller reads and converts values."""
    from homeassistant.helpers import entity_registry as _er
    if registry is None:
        try:
            registry = _er.async_get(hass)
        except Exception:  # noqa: BLE001 — glob fallback stands alone
            return {}
    found: Dict[str, str] = {}
    try:
        entries = list(registry.entities.values())
    except Exception:  # noqa: BLE001 — un-loaded/mocked registry: globs stand alone
        return {}
    for e in entries:
        if getattr(e, "disabled_by", None):
            continue
        # (#1103) SEM's own number.sem_battery_capacity holds the SAVED size.
        if getattr(e, "platform", None) == DOMAIN:
            continue
        eid = str(e.entity_id)
        if not eid.startswith(("sensor.", "number.")):
            continue
        for spec in _SPEC_REGISTRY_KEYS:
            if spec in found:
                continue
            # (#915) hand-written keys plus this integration's own declared
            # aliases — see _spec_keys for why they are additive.
            # (07.09 re-audit) THE one matcher — this had its own copy,
            # which honoured no exact_only at all: a HAND-WRITTEN spec key
            # the roster later marks exact_only (Marstek's
            # `max_discharge_power`, a suffix of `system_max_discharge_power`)
            # still matched the wrong entity by unique_id, whichever the
            # registry yielded first.
            if _spec_matches(e, spec, str(getattr(e, "platform", ""))):
                found[spec] = eid
    return found


# (#1354) The discharge settings' own ranges (number.py). A detected
# rating is snapped into them so the field never shows a value it cannot
# hold (a stored 750 W showed as 1000 W on the slider).
_DISCHARGE_RANGE = (500, 25000)
_ASSIST_RANGE = (1000, 25000)


def _discharge_rating_w(state: State) -> float | None:
    """The battery's discharge RATING in W, or None.

    (#1354) A ``number`` entity is a writable LIMIT: its state is whatever
    was last written (often by SEM itself, e.g. 750 W), never the rating.
    Its ``max`` attribute is the hardware ceiling. A sensor reports the
    rating as its state.
    """
    try:
        if str(state.entity_id).startswith("number."):
            val = finite_float((state.attributes or cast("dict[str, Any]", {})).get("max"))
        else:
            val = finite_float(state.state)
    except (TypeError, ValueError):
        return None
    return val if val > 0 else None


def _place_discharge_rating(detected: Dict[str, float], val: float) -> None:
    lo, hi = _DISCHARGE_RANGE
    detected["battery_max_discharge_power"] = float(round(min(max(val, lo), hi), 0))
    lo, hi = _ASSIST_RANGE
    detected["battery_assist_max_power"] = float(round(min(max(val, lo), hi), 0))


def _detect_hardware_specs(hass: HomeAssistant, registry: Any = None) -> Dict[str, float]:
    """Auto-detect battery capacity, system size, and max discharge from hardware.

    (#848) Registry-first: stable ``translation_key``/``unique_id`` matches
    win; the entity_id globs below remain as the last-resort fallback for
    integrations without stable keys. Returns only the values it found.
    """
    detected: Dict[str, float] = {}

    # ── the registry ladder rung ─────────────────────────────────────
    for spec, eid in _spec_from_registry(hass, registry=registry).items():
        state = hass.states.get(eid)
        if state is None:
            continue
        if spec == "battery_max_discharge_power":
            rating = _discharge_rating_w(state)
            if rating is not None:
                _place_discharge_rating(detected, rating)
            continue
        try:
            val = finite_float(state.state)
        except (TypeError, ValueError):
            continue
        if val <= 0:
            continue
        if spec == "battery_capacity_kwh":
            labelled = bool(normalize_unit(state))
            val = cast(float, energy_state_to_kwh(state, default=val))
            if not labelled and val > 500:
                val = val / 1000
            detected[spec] = round(val, 1)
        elif spec == "system_size_kwp":
            if val > 100:                      # W → kWp
                detected[spec] = round(val / 1000, 1)

    # Battery capacity (Wh or kWh)
    capacity_patterns = [
        "sensor.*akkukapazitat*",      # Huawei (Wh)
        "sensor.*battery_capacity*",    # Generic (kWh or Wh)
        "sensor.*usable_capacity*",     # SolarEdge, generic
        "sensor.*rated_capacity*",      # BYD, generic
    ]
    for pattern in capacity_patterns:
        import fnmatch
        for state in hass.states.async_all("sensor"):
            # (#1103) SEM's own sensors are results, never hardware facts.
            if fnmatch.fnmatch(state.entity_id, pattern) \
                    and not is_sem_entity(hass, state.entity_id, registry):
                try:
                    val = finite_float(state.state)
                    if val > 0:
                        # #641 — the unit half goes through units.py (so MWh
                        # converts too). The ``> 500`` magnitude heuristic
                        # applies ONLY to an UNLABELLED counter, which is the
                        # case it was written for: applying it after a unit
                        # conversion would divide a labelled 600 kWh bank twice.
                        labelled = bool(normalize_unit(state))
                        val = cast(float, energy_state_to_kwh(state, default=val))
                        if not labelled and val > 500:
                            val = val / 1000  # unlabelled Wh → kWh
                        detected["battery_capacity_kwh"] = round(val, 1)
                        break
                except (ValueError, TypeError):
                    continue
        if "battery_capacity_kwh" in detected:
            break

    # Inverter rated power (W → kWp)
    power_patterns = [
        "sensor.*nennleistung*",         # Huawei (W)
        "sensor.*rated_power*",          # Generic (W)
        "sensor.*nominal_power*",        # SolarEdge (W)
        "sensor.*max_power*",            # Generic
    ]
    for pattern in power_patterns:
        import fnmatch
        for state in hass.states.async_all("sensor"):
            if fnmatch.fnmatch(state.entity_id, pattern) and "inverter" in state.entity_id.lower() \
                    and not is_sem_entity(hass, state.entity_id, registry):
                try:
                    val = finite_float(state.state)
                    if val > 100:  # Must be in W
                        detected["system_size_kwp"] = round(val / 1000, 1)
                        break
                except (ValueError, TypeError):
                    continue
        if "system_size_kwp" in detected:
            break

    # Battery max discharge power (W)
    discharge_patterns = [
        "number.*maximale_entladeleistung*",  # Huawei
        "number.*max_discharge*",              # Generic
        "sensor.*max_discharge_power*",        # SolarEdge, generic
    ]
    for pattern in discharge_patterns:
        import fnmatch
        for state in hass.states.async_all(["number", "sensor"]):
            if fnmatch.fnmatch(state.entity_id, pattern) \
                    and not is_sem_entity(hass, state.entity_id, registry):
                rating = _discharge_rating_w(state)
                if rating is not None:
                    _place_discharge_rating(detected, rating)
                    break
        if "battery_max_discharge_power" in detected:
            break

    if detected:
        _LOGGER.info("Hardware auto-detected: %s", detected)

    return detected


class SolarEnergyManagementConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Handle a config flow for Solar Energy Management."""

    # v4 (#255): per-charger settings seeded from globals (async_migrate_entry).
    # v5 (#277 Phase A): per-charger charge_mode derived from legacy toggles.
    # v6 (#277 Phase B): re-derive charge_mode for the pv+tariff combinations
    #     Phase A's derivation silently dropped.
    # v7 (#277 Phase C): drop the dead ev_charging_mode key (charge_mode is
    #     authoritative now; the legacy select + 3 legacy switches are gone).
    # v8 (#359): flip tariff_classification_mode static→percentile when
    #     tariff_mode == "dynamic".
    # v9 (#440 ADR 0010 #3): add ``vehicle_min_current`` to each
    #     ``ev_chargers`` entry (default None = use the loadpoint
    #     ``ev_min_current``). Optional per-car handshake-floor override.
    # v10 (#441): rename per-charger ``ev_night_initial_current`` to
    #     ``initial_current`` (decouples from the misleading "night"
    #     prefix — the value is the session-start ramp current, applied
    #     whenever a session begins). Display: "Vehicle Start Amps".
    # v17 (#758): write ``energy_plan_actuation`` down explicitly on upgrade
    #     and announce it once. The v1.8 plan drives hardware; the default
    #     is on, and a default nobody was told about is not consent.
    VERSION = 18
    # v18.2 (#876): fill the Energy-Dashboard COUNTER keys into entries that
    #     predate the config-flow merge at ``_async_step_energy_source``.
    #     A minor bump, because it only ADDS keys — but it has to be declared
    #     here or HA never calls async_migrate_entry at all: an entry at 18.1
    #     already matches a handler that declares no MINOR_VERSION, so the
    #     migration would sit in the file and never run. PROD sat at 18.1 for
    #     nine months with the backfill dead behind one missing key.
    # v18.3 (#1528): three settings saved under an old name move to the one
    #     name SEM reads (``battery_cycle_cost_per_kwh``,
    #     ``enable_keba_notifications``, ``min_solar_power``). A minor bump,
    #     so an older SEM still loads the entry; it reads the new names first.
    MINOR_VERSION = 3

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: config_entries.ConfigEntry) -> config_entries.OptionsFlow:
        """Get the options flow for this handler."""
        return OptionsFlowHandler(config_entry)

    def __init__(self) -> None:
        """Initialize the config flow."""
        self._data: dict[str, Any] = {}
        self._errors: dict[str, Any]
        self._errors = {}
        self._energy_dashboard_config: EnergyDashboardConfig | None = None
        self._detector: EVChargerDetector | None
        self._detector = None

    async def async_step_integration_discovery(
        self, discovery_info: dict[str, Any]
    ) -> ConfigFlowResult:
        """Handle integration discovery (#44).

        Triggered when a supported inverter integration (huawei_solar,
        solaredge, fronius, goodwe, enphase_envoy, sma, growatt_server,
        solis, powerwall, kostal_plenticore, solax, victron) is loaded.
        Suggests SEM setup if Energy Dashboard is configured.
        """
        await self.async_set_unique_id(DOMAIN)
        # Reload on rediscovery to pick up updated version/device info
        # (quality scale: discovery-update-info)
        self._abort_if_unique_id_configured(reload_on_update=True)

        # (#915) Discovery used to stand down unless the Energy Dashboard
        # was already complete — so the one moment SEM KNOWS a supported
        # inverter just appeared was also the moment it said nothing. The
        # user step now handles an empty dashboard by asking the box, so
        # discovery can simply offer the install.
        return await self.async_step_user()

    async def async_step_sources(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """(#915) Name the three sensors SEM reads, without the Energy
        Dashboard.

        Reached only when the dashboard cannot answer. Every field is
        pre-filled from what this box already runs — the integration's own
        declared entity names first, the plain shape of a power sensor
        second — so the common case is *confirm*, not *hunt through four
        hundred entities*. Solar and grid are required because SEM cannot
        compute a surplus without them; battery is optional, since plenty of
        installs have none.

        Nothing here is bound silently: the flow shows the proposal, the
        user accepts or replaces it, and the sign convention is still
        detected from live values rather than assumed.
        """
        errors: dict[str, str] = {}
        proposals = {}
        try:
            from .hardware_detection import propose_energy_sources
            proposals = propose_energy_sources(self.hass)
        except Exception:  # noqa: BLE001 — a proposal never breaks an install
            proposals = {}

        if user_input is not None:
            solar = (user_input.get("solar_power_sensor") or "").strip()
            grid = (user_input.get("grid_import_power_sensor") or "").strip()
            soc = (user_input.get("battery_soc_sensor") or "").strip()
            # (#915) A combined grid sensor is not something every brand
            # HAS. Growatt (pattern E), Anker's official integration and
            # Senec publish import and export as two positive sensors and
            # nothing else — demanding a combined one would stop exactly the
            # installs this step exists to rescue. Either answer is enough,
            # and the pair must be whole: half of it reads as a meter that
            # only ever imports.
            split_in = (user_input.get("grid_import_power_entity") or "").strip()
            split_out = (user_input.get("grid_export_power_entity") or "").strip()
            if not solar:
                errors["solar_power_sensor"] = "required"
            if split_in or split_out:
                if not split_in:
                    errors["grid_import_power_entity"] = "required"
                if not split_out:
                    errors["grid_export_power_entity"] = "required"
            elif not grid:
                errors["grid_import_power_sensor"] = "required"
            if not errors:
                battery = (user_input.get("battery_power_sensor") or "").strip()
                # Both key sets, deliberately. ``solar_production_sensor`` /
                # ``grid_power_sensor`` are what SensorReader's LEGACY path
                # consumes, and that is the path this install takes — the
                # Energy Dashboard could not answer, so nothing feeds
                # ``set_energy_dashboard_config`` and the reader falls back
                # to these. The dashboard-shaped names are written too
                # because the rest of the integration (flags, diagnostics,
                # the Config card's pickers) reads those. Writing only the
                # dashboard-shaped ones installed cleanly and then read 0 W
                # from a 4.2 kW inverter — caught on the .46 rig.
                self._data.update({
                    "solar_production_sensor": solar,
                    "grid_power_sensor": grid,
                    "solar_power_sensor": solar,
                    "grid_import_power_sensor": grid,
                    "battery_power_sensor": battery,
                    "battery_soc_sensor": soc,
                    "has_solar": True,
                    "has_grid": True,
                    "has_battery": bool(battery),
                    "has_ev": False,
                    # (#915) Recorded so a support thread can tell a manual
                    # install from a dashboard-derived one at a glance.
                    "sources_from": "manual",
                })
                if split_in and split_out:
                    # The keys SensorReader reads for a declared pair, on
                    # BOTH of its paths since #915 — this install is on the
                    # legacy one by definition.
                    self._data["grid_import_power_entity"] = split_in
                    self._data["grid_export_power_entity"] = split_out
                self._data["observer_mode"] = user_input.get(
                    "observer_mode", DEFAULT_OBSERVER_MODE)
                self._data["vacation_mode"] = False
                self._data["energy_plan_actuation"] = True
                return await self.async_step_hardware()

        def _sug(key: str) -> dict[str, Any]:
            hit = proposals.get(key)
            return {"suggested_value": hit["entity"]} if hit else {}

        found_lines = []
        for key, label in (("solar_power_sensor", "Solar"),
                           ("grid_import_power_sensor", "Grid"),
                           ("grid_import_power_entity", "Grid import"),
                           ("grid_export_power_entity", "Grid export"),
                           ("battery_power_sensor", "Battery"),
                           ("battery_soc_sensor", "Battery charge")):
            hit = proposals.get(key)
            if hit:
                found_lines.append(
                    f"  • {label}: `{hit['entity']}` — {hit['why']}")
        summary = ("\n".join(found_lines) if found_lines
                   else "  • nothing recognised — pick the sensors yourself")

        return self.async_show_form(
            step_id="sources",
            data_schema=vol.Schema({
                vol.Required(
                    "solar_power_sensor", description=_sug("solar_power_sensor"),
                ): _power_sensor_selector(getattr(self, "hass", None)),
                vol.Optional(
                    "grid_import_power_sensor",
                    description=_sug("grid_import_power_sensor"),
                ): _power_sensor_selector(getattr(self, "hass", None)),
                # …or the two-sided pair, for meters that have no combined
                # reading. Both positive; SEM computes export − import.
                vol.Optional(
                    "grid_import_power_entity",
                    description=_sug("grid_import_power_entity"),
                ): _power_sensor_selector(getattr(self, "hass", None)),
                vol.Optional(
                    "grid_export_power_entity",
                    description=_sug("grid_export_power_entity"),
                ): _power_sensor_selector(getattr(self, "hass", None)),
                vol.Optional(
                    "battery_power_sensor",
                    description=_sug("battery_power_sensor"),
                ): _power_sensor_selector(getattr(self, "hass", None)),
                vol.Optional(
                    "battery_soc_sensor",
                    description=_sug("battery_soc_sensor"),
                ): selector.EntitySelector(
                    selector.EntitySelectorConfig(domain="sensor",
                                                  device_class="battery")),
                vol.Optional(
                    "observer_mode", default=DEFAULT_OBSERVER_MODE,
                ): selector.BooleanSelector(),
            }),
            description_placeholders={"summary": summary,
                                      "url": "/config/energy"},
            errors=errors,
        )

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle the initial step - check Energy Dashboard configuration."""
        errors: dict[str, str] = {}

        # Read Energy Dashboard configuration
        self._energy_dashboard_config = await read_energy_dashboard_config(self.hass)

        # (#915) The Energy Dashboard is SEM's first anchor, not its only
        # one. It used to be both: a missing or half-filled dashboard ended
        # the install with "go configure a different page and start again" —
        # the hardest wall in SEM's onboarding, and one that asks the user to
        # map ENERGY counters when SEM steers on POWER. When it cannot
        # answer, ask the box instead: which energy integrations are
        # installed, and what does each call the three sensors SEM needs.
        if (self._energy_dashboard_config is None
                or not self._energy_dashboard_config.is_minimally_configured()):
            return await self.async_step_sources()

        # (#1213) Energy Dashboard found. Show what SEM reads, as watts, and
        # ask about the grid only when SEM is not sure of it. A new user
        # decides here whether SEM is for them, so the common case stays one
        # look and one click, and no sensor name shows unless asked for.
        if user_input is not None:
            return await self._finish_dashboard_sources(
                self._own_sensor_picks(user_input))

        check = self._build_setup_check()
        if check.ask == ASK_MISSING:
            return await self.async_step_pick_grid()
        if check.ask is not None:
            return await self.async_step_check_grid()

        p = await self._setup_placeholders()
        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema(self._own_sensors_section()),
            description_placeholders={
                "solar": p["solar"], "grid": p["grid"], "battery": p["battery"],
                "why": p["why"]},
            errors=errors,
        )

    async def async_step_check_grid(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """(#1213) One question: is the house buying or sending right now?"""
        check = self._check()
        if user_input is not None:
            picks = self._own_sensor_picks(user_input)
            updates = answer_updates(
                check, user_input.get("grid_answer"),
                picked_grid=picks.get("grid_power_sensor"))
            updates.update(picks)
            return await self._finish_dashboard_sources(updates)
        p = await self._setup_placeholders()
        return self.async_show_form(
            step_id="check_grid",
            data_schema=vol.Schema({
                vol.Required("grid_answer"): selector.SelectSelector(
                    selector.SelectSelectorConfig(
                        options=list(check.answers()),
                        mode=selector.SelectSelectorMode.LIST,
                        translation_key="setup_grid_answer",
                    )),
                **self._own_sensors_section(),
            }),
            description_placeholders={
                "solar": p["solar"], "grid": p["grid"], "battery": p["battery"],
                "why": p["why"]},
        )

    async def async_step_pick_grid(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """(#1213) No grid power sensor found: offer a picker, never block."""
        if user_input is not None:
            picked = (user_input.get("grid_power_sensor") or "").strip()
            updates = {"grid_power_sensor": picked} if picked else {}
            updates.update(self._own_sensor_picks(user_input))
            return await self._finish_dashboard_sources(updates)
        # No prefill: "press Submit to skip" must never pin a guess.
        p = await self._setup_placeholders()
        return self.async_show_form(
            step_id="pick_grid",
            data_schema=vol.Schema({
                vol.Optional("grid_power_sensor"):
                    _power_sensor_selector(getattr(self, "hass", None)),
                **self._own_sensors_section(grid=False),
            }),
            description_placeholders={
                "solar": p["solar"], "grid": p["grid"], "battery": p["battery"],
                "why": p["why"]},
        )

    def _build_setup_check(self) -> SetupCheck:
        try:
            from .hardware_detection import propose_energy_sources
            proposals = propose_energy_sources(self.hass)
        except Exception:  # noqa: BLE001 — a proposal never breaks an install
            proposals = {}
        self._setup_check = build_setup_check(
            self.hass, self._energy_dashboard_config, proposals)
        return self._setup_check

    def _check(self) -> Any:
        """The check this flow showed; built now if a submit came first."""
        return getattr(self, "_setup_check", None) or self._build_setup_check()

    def _found_sources(self) -> dict[str, str | None]:
        """The sensor each picker starts from: what SEM reads today."""
        cfg: Any
        cfg = self._energy_dashboard_config
        return {
            "solar_production_sensor": (cfg.solar_power
                                        if self._one_solar() else None),
            "grid_power_sensor": self._check().grid_entity,
            "battery_power_sensor": (cfg.battery_power
                                     if self._one_combined_battery() else None),
            # (#1373) a fleet's SOC is the average of its batteries: no one
            # sensor is what SEM reads, so none is offered as found
            "battery_soc_sensor": one_battery_soc(cfg),
        }

    # A home with two inverters or two batteries sums them, and one picker
    # cannot replace a sum, so it is not offered there.
    def _one_solar(self) -> bool:
        return len(cast(Any, self._energy_dashboard_config).solar_power_list or []) <= 1

    def _one_combined_battery(self) -> bool:
        cfg: Any
        cfg = self._energy_dashboard_config
        return (len(battery_units(cfg)) <= 1
                and not cfg.battery_power_pairs)

    def _own_sensors_section(self, grid: bool = True) -> dict[str, Any]:
        """The pickers, closed: most people never open them."""
        found = self._found_sources()
        hass: Any
        hass = getattr(self, "hass", None)
        # The picker rejects a value outside its list, and the form sends the
        # prefill back: a found sensor the picker cannot offer would block a
        # section the user never opened.
        allowed = set(power_sensor_ids(hass)) if hass is not None else set()
        fields: dict[str, Any] = {}
        for key in ("solar_production_sensor", "grid_power_sensor",
                    "battery_power_sensor", "battery_soc_sensor"):
            if key == "grid_power_sensor" and not grid:
                continue
            if key == "solar_production_sensor" and not self._one_solar():
                continue
            if key == "battery_power_sensor" and not self._one_combined_battery():
                continue
            keep = found.get(key) and (key == "battery_soc_sensor"
                                       or not allowed or found[key] in allowed)
            hint = {"suggested_value": found[key]} if keep else {}
            if key == "battery_soc_sensor":
                pick = selector.EntitySelector(selector.EntitySelectorConfig(
                    domain="sensor", device_class="battery"))
            else:
                pick = _power_sensor_selector(getattr(self, "hass", None))
            fields[vol.Optional(key, description=hint)] = pick
        return {vol.Optional("own_sensors"): section(
            vol.Schema(fields), {"collapsed": True})}

    def _own_sensor_picks(self, user_input: dict[str, Any]) -> dict[str, Any]:
        """Only a pick that differs from what SEM found is written: a
        prefilled picker sent back unchanged must not pin anything."""
        found = self._found_sources()
        picks = user_input.get("own_sensors") or {}
        out: dict[str, Any] = {}
        for key, value in picks.items():
            value = (value or "").strip() if isinstance(value, str) else value
            if value and value != found.get(key):
                out[key] = value
        return out

    @staticmethod
    def _why(words: dict[str, str], check: Any) -> str:
        # (#1213 review) "Use the other meter" can appear even when the
        # grid reading itself was not guessed — the hint must not be
        # gated on ASK_GUESSED, or the option names nothing to pick.
        why = words["why_guessed"] if check.ask == ASK_GUESSED else ""
        if check.other_grid:
            # the "use the other meter" answer must name what it pins
            why += f"\n→ {check.other_grid}, {fmt_w(check.other_grid_w)}"
        return why

    async def _setup_placeholders(self) -> dict[str, str]:
        """Plain watts. No direction: a meter's sign is the brand's choice
        and SEM learns it only after install (see setup_check)."""
        check = self._check()
        words = await _setup_words(self.hass)
        none = words["none"]
        battery = none
        if check.battery_w is not None or check.soc is not None:
            parts = [fmt_w(check.battery_w)] if check.battery_w is not None else []
            if check.soc is not None:
                parts.append(f"{round(check.soc)} %")
            battery = ", ".join(parts)
        return {
            "solar": fmt_w(check.solar_w) if check.solar_w is not None else none,
            "grid": fmt_w(check.grid_w) if check.grid_w is not None else none,
            "battery": battery,
            "why": self._why(words, check),
        }

    async def _finish_dashboard_sources(self, updates: dict[str, Any]) -> ConfigFlowResult:
        self._data.update(cast(Any, self._energy_dashboard_config).to_dict())
        self._data.update(updates)
        # (#1213) Watch-only is the default and is no longer asked here:
        # one switch fewer on the screen that decides if a user stays.
        self._data["observer_mode"] = DEFAULT_OBSERVER_MODE
        # (#777) Record ALL persisted-switch defaults explicitly at
        # install: a key present in entry data means "this install
        # chose", so a dead install's restore-store ghost can never
        # speak for a fresh one. Only true legacy upgrades (no key
        # anywhere) keep the restore-state fallback.
        self._data["vacation_mode"] = False
        self._data["energy_plan_actuation"] = True
        return await self.async_step_hardware()

    async def async_step_ev_charger(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle the EV charger control configuration step."""
        errors: dict[str, str] = {}

        # Initialize hardware detector for EV control entity detection
        if self._detector is None:
            self._detector = HardwareDetector(self.hass)

        if user_input is not None:
            # Validate EV charger entities
            validation_errors = self._detector.validate_ev_configuration(user_input)
            if validation_errors:
                errors.update(validation_errors)
                _LOGGER.error(f"EV validation failed: {validation_errors}")

            # Validate optional entity IDs exist in HA and have usable state (#32)
            for entity_key in (
                "ev_charger_service_entity_id",
                "ev_current_sensor",
                "ev_total_energy_sensor",
            ):
                entity_id = user_input.get(entity_key, "")
                if entity_id:
                    state = self.hass.states.get(entity_id)
                    if not state:
                        errors[entity_key] = "entity_not_found"
                    elif state.state in ("unknown", "unavailable"):
                        _LOGGER.warning(
                            "Entity %s exists but has state '%s' — may cause issues",
                            entity_id, state.state,
                        )

            if not errors:
                # Store EV charger entities and continue to the hardware step
                _submitted = dict(user_input)
                _merge_form_input(self, self._data, user_input)
                _carry_hidden_wiring(getattr(self, "_ev_discovered", None) or {},
                                     _submitted, self._data)
                return await self.async_step_hardware()

        # Primary: integration-aware registry discovery (KEBA, Easee, go-eCharger, Wallbox).
        # This filters by entity registry platform and device_class, so it never matches
        # unrelated devices like generic smart plugs.
        # (#1032) the user confirms this form, so a charger the roster's roles
        # found may be offered here
        suggestions = discover_ev_charger_from_registry(self.hass, include_roles=True)
        # (#1054 review) what the crawler found, kept for the submit: the
        # wiring no field shows travels with the charger from here
        self._ev_discovered = dict(suggestions or {})

        # (#1032) ONE reader: a field the crawler cannot fill is left for the
        # user — never filled from a second, pattern-based reader.

        # Pre-fill from Energy Dashboard if available
        if self._energy_dashboard_config and self._energy_dashboard_config.has_ev:
            if self._energy_dashboard_config.ev_power and not suggestions.get("ev_charging_power_sensor"):
                suggestions["ev_charging_power_sensor"] = self._energy_dashboard_config.ev_power
            if self._energy_dashboard_config.ev_energy and not suggestions.get("ev_total_energy_sensor"):
                suggestions["ev_total_energy_sensor"] = self._energy_dashboard_config.ev_energy

        # Helper for optional EntitySelector fields: HA rejects default="" because
        # an empty string is neither a valid entity_id nor None. Use suggested_value
        # via the field description so the prefill is shown without becoming a
        # hard default.
        def _opt_entity_default(key: str) -> str | None:
            v = suggestions.get(key)
            return v if v is not None else None

        return self.async_show_form(
            step_id="ev_charger",
            data_schema=vol.Schema({
                # EV Charger Control Entities (Required for solar optimization)
                # Accept both binary_sensor and sensor for Easee/GoodWe (#68)
                vol.Required(
                    "ev_connected_sensor",
                    default=suggestions.get("ev_connected_sensor", ""),
                ): selector.EntitySelector(
                    selector.EntitySelectorConfig(domain=["binary_sensor", "sensor"])
                ),
                vol.Required(
                    "ev_charging_sensor",
                    default=suggestions.get("ev_charging_sensor", ""),
                ): selector.EntitySelector(
                    selector.EntitySelectorConfig(domain=["binary_sensor", "sensor"])
                ),
                vol.Required(
                    "ev_charging_power_sensor",
                    default=suggestions.get("ev_charging_power_sensor", ""),
                ): _power_sensor_selector(getattr(self, "hass", None)),

                # EV Charger Control — pick ONE of the two paths below:
                #   • Number entity (Wallbox, go-eCharger, Heidelberg, OpenWB, Ohme, V2C, …)
                #   • Service call    (KEBA, Easee, Zaptec, OCPP, …)
                vol.Optional(
                    "ev_current_control_entity",
                    description={"suggested_value": _opt_entity_default("ev_current_control_entity")},
                ): selector.EntitySelector(
                    selector.EntitySelectorConfig(domain="number")
                ),
                # (#1214) a suggestion, never a default: HA refills an
                # emptied field with its default, so it could not be erased
                vol.Optional(
                    "ev_charger_service",
                    description={"suggested_value": suggestions.get("ev_charger_service") or None},
                ): selector.TextSelector(
                    selector.TextSelectorConfig(
                        type=selector.TextSelectorType.TEXT
                    )
                ),
                vol.Optional(
                    "ev_charger_service_entity_id",
                    description={"suggested_value": _opt_entity_default("ev_charger_service_entity_id")},
                ): selector.EntitySelector(
                    selector.EntitySelectorConfig(domain=["binary_sensor", "number", "sensor", "switch"])
                ),

                # Optional readback sensors
                vol.Optional(
                    "ev_current_sensor",
                    description={"suggested_value": _opt_entity_default("ev_current_sensor")},
                ): selector.EntitySelector(
                    selector.EntitySelectorConfig(
                        domain="sensor",
                        device_class="current"
                    )
                ),
                vol.Optional(
                    "ev_total_energy_sensor",
                    description={"suggested_value": _opt_entity_default("ev_total_energy_sensor")},
                ): selector.EntitySelector(
                    selector.EntitySelectorConfig(
                        domain="sensor",
                        device_class="energy"
                    )
                ),
                # #397: per-charger tunables — `ev_surplus_priority`,
                # `daily_ev_target` + `_max`,
                # `ev_min_current`, `ev_target_soc` + `_max`,
                # `ev_battery_capacity_kwh`, `vehicle_soc_entity` — all live
                # in OptionsFlow only. PR #390 surfaced them at install time
                # and the resulting 16-field step became the biggest install
                # drop-off; the original slim-3-step design at line ~440 is
                # the right shape per the SaaS-onboarding research. The
                # Wallbox install-time blocker (`ev_current_control_entity`)
                # is the only #390 field that stays — it's not a tunable, it's
                # a control-path requirement no default can substitute for.
            }),
            errors=errors
        )

    @staticmethod
    def _install_defaults() -> dict[str, Any]:
        """Return the default values for fields the install flow no longer asks.

        These keys are read by the coordinator (and various sub-modules) at
        startup. Asking the user for every one of them is overwhelming, so the
        slim install flow stores sensible defaults silently and lets advanced
        users tune them later via the OptionsFlow or the runtime number
        entities. Keep this in sync with the OptionsFlowHandler so the same
        keys are editable post-install.
        """
        return {
            # Coordinator loop
            "update_interval": DEFAULT_UPDATE_INTERVAL,
            # 4-zone SOC strategy thresholds (see docs/ARCHITECTURE.md)
            "battery_priority_soc": DEFAULT_BATTERY_PRIORITY_SOC,
            "battery_buffer_soc": DEFAULT_BATTERY_BUFFER_SOC,
            "battery_auto_start_soc": DEFAULT_BATTERY_AUTO_START_SOC,
            # Solar / power gates
            "minimum_solar_power": DEFAULT_MIN_SOLAR_POWER,
            # Daily target & battery assist
            "daily_ev_target": DEFAULT_DAILY_EV_TARGET,
            "battery_assist_max_power": DEFAULT_BATTERY_ASSIST_MAX_POWER,
            "battery_assist_min_surplus": DEFAULT_BATTERY_ASSIST_MIN_SURPLUS,
            # Battery discharge protection (entity is auto-detected separately)
            "battery_discharge_protection_enabled": DEFAULT_BATTERY_DISCHARGE_PROTECTION_ENABLED,
            "battery_max_discharge_power": DEFAULT_BATTERY_MAX_DISCHARGE_POWER,
            # Energy source selection
            "prefer_hardware_energy": DEFAULT_PREFER_HARDWARE_ENERGY,
            "energy_source_auto": DEFAULT_ENERGY_SOURCE_AUTO,
            # ``smart_night_charging`` removed in #277 Phase C — the
            # named ``charge_mode`` carries that intent now.
            # Notifications — sensible defaults; tune in OptionsFlow
            "enable_charger_notifications": True,
            "enable_mobile_notifications": False,
            "mobile_notification_service": "",
            # Load management — the grid ceiling used to be asked at install
            # (#717 removed that field: it duplicated the live Control-tab
            # slider and the Configure fallback, see docs/UI_PATTERNS.md).
            # Every value here is a safe default the user can tune later.
            "load_management_enabled": DEFAULT_LOAD_MANAGEMENT_ENABLED,
            "target_peak_limit": DEFAULT_TARGET_PEAK_LIMIT,
            "peak_limit_unlimited": DEFAULT_PEAK_LIMIT_UNLIMITED,
            "warning_peak_level": DEFAULT_WARNING_PEAK_LEVEL,
            "emergency_peak_level": DEFAULT_EMERGENCY_PEAK_LEVEL,
            # #442 slim install: explicit empty EV chargers list so
            # downstream code reading ``config["ev_chargers"]`` always
            # finds a list (even though ``.get("ev_chargers") or []``
            # would also work). Users add their first charger from the
            # dashboard Configuration tab → OptionsFlow ``ev_charger_add``.
            "ev_chargers": [],
        }

    async def async_step_hardware(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Final install step: dashboard style + auto-detected hardware.

        The grid peak limit used to be asked here too, but it duplicated the
        live Control-tab slider and the Configure options-flow fallback —
        three places to set one number (#717). It now seeds from
        ``DEFAULT_TARGET_PEAK_LIMIT`` like every other tunable and is tuned
        post-install. Auto-detects the inverter's battery discharge control
        entity from the entity registry. All other tunables are filled from
        ``_install_defaults()`` so the coordinator boots with a complete
        config dict.
        """
        errors: dict[str, str] = {}

        if user_input is not None:
            # (#1133) Outside the try: the abort must reach HA as an abort.
            # Inside, the broad ``except`` caught it, logged it as an
            # unexpected error and showed the form again.
            await self.async_set_unique_id(DOMAIN)
            self._abort_if_unique_id_configured()
            try:
                # Apply silent defaults first, then layer hardware auto-detection,
                # user's hardware answers, and discharge entity on top.
                merged: dict[str, Any] = {}
                merged.update(self._install_defaults())
                merged.update(_detect_hardware_specs(self.hass))
                merged.update(self._data)
                _merge_form_input(self, merged, user_input)

                discharge_entity = discover_inverter_from_registry(
                    self.hass, self._energy_dashboard_config
                )
                if discharge_entity:
                    merged["battery_discharge_control_entity"] = discharge_entity
                else:
                    # Coordinator fallback expects the key to be present even
                    # if empty so config.get() returns "".
                    merged.setdefault("battery_discharge_control_entity", "")

                # (#845) The operating-policy selector, found by vocabulary.
                merged.setdefault(
                    "battery_operating_mode_entity",
                    _suggest_battery_mode_entity(self.hass) or "")

                # Wrap flat EV keys into ev_chargers list (#112 multi-charger).
                # #442: ``_install_defaults()`` now sets ``ev_chargers: []`` so
                # downstream code always finds a list. Treat both "missing" and
                # "empty list" as the wrap-eligible state.
                if merged.get("ev_charging_power_sensor") and not merged.get("ev_chargers"):
                    _EV_KEYS = [
                        "ev_connected_sensor", "ev_charging_sensor",
                        "ev_charging_power_sensor", "ev_charger_service",
                        "ev_charger_service_entity_id", "ev_current_sensor",
                        "ev_total_energy_sensor", "ev_session_energy_sensor",
                        "ev_service_param_name", "ev_service_device_id",
                        "ev_start_stop_entity", "ev_charge_mode_entity",
                        "ev_charge_mode_start", "ev_charge_mode_stop",
                        "ev_start_service", "ev_start_service_data",
                        "ev_stop_service", "ev_stop_service_data",
                        "ev_charger_service_data",
                        "ev_charger_needs_cycle", "ev_surplus_priority",
                        # Wallbox-style control path (#384 Part 2 kept). The
                        # other 8 per-charger fields from #390 reverted to
                        # OptionsFlow-only in #397 — they were tunables with
                        # sensible defaults, not install-time blockers.
                        "ev_current_control_entity",
                    ]
                    charger_0 = {"id": "ev_charger", "name": "EV Charger"}
                    for k in _EV_KEYS:
                        if merged.get(k) is not None:
                            charger_0[k] = merged[k]
                    merged["ev_chargers"] = [charger_0]

                self._data = merged
                return self.async_create_entry(
                    title="Solar Energy Management",
                    data=self._data,
                )
            except Exception:
                _LOGGER.exception("Unexpected exception creating entry")
                errors["base"] = "unknown"

        # Best-effort preview of the auto-detected discharge entity for the
        # description placeholder so the user can see what was found.
        detected_discharge = discover_inverter_from_registry(
            self.hass, self._energy_dashboard_config
        )
        discharge_summary = (
            f"`{detected_discharge}`" if detected_discharge else "(not auto-detected)"
        )

        return self.async_show_form(
            step_id="hardware",
            data_schema=vol.Schema({
                # Opt-in: generate the SEM Lovelace dashboard right after the
                # config entry is created. The post-setup hook in __init__.py
                # consumes this flag exactly once and clears it from
                # entry.data so the dashboard isn't regenerated on every
                # restart.
                vol.Optional(
                    "generate_dashboard_on_install",
                    default=True,
                ): selector.BooleanSelector(),
            }),
            description_placeholders={
                "discharge_entity": discharge_summary,
            },
            errors=errors,
        )



    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle reconfiguration of the integration."""
        errors: dict[str, str] = {}

        reconfigure_entry = self._get_reconfigure_entry()
        current_config = {**reconfigure_entry.data, **reconfigure_entry.options}
        # (#990) Same wall as the options dialog's first page: the charger
        # trio was REQUIRED, so a home with no charger could not save this
        # page at all. Without a charger the three are optional, and they
        # are checked only once the user starts filling them in.
        # (#1258) A charger kept only in the list has no flat trio: this page
        # saves flat keys into entry.data only, and a single charger's
        # readers prefer those, so filling them would split the charger in
        # two. The trio is left off and the page says where the charger is.
        has_charger = has_managed_charger(current_config)
        list_only = bool(current_config.get("ev_chargers")) and not any(
            current_config.get(k) for k in EV_REQUIRED_SENSORS)
        # (#1247) SEM reads the first charger's own copy before the flat keys
        # (``__init__._cfg``), so the page shows and saves that copy too.
        from .charger_refs import first_card, flat_wiring_is_of, registry_device_of
        from .hardware_detection import CHARGER_WIRING_KEYS
        cards = current_config.get("ev_chargers") or []
        card0 = first_card(cards) or {}
        flat_is_first = not card0 or flat_wiring_is_of(
            card0, current_config, registry_device_of(self.hass))

        def shown(key: str) -> Any:
            v = card0.get(key)
            if v is None and (flat_is_first or key not in CHARGER_WIRING_KEYS):
                v = current_config.get(key)
            return v

        if user_input is not None:
            # Validate EV charger entities if provided
            if self._detector is None:
                self._detector = HardwareDetector(self.hass)

            if not list_only and (
                    has_charger or any(user_input.get(k) for k in EV_REQUIRED_SENSORS)):
                validation_errors = self._detector.validate_ev_configuration(user_input)
                if validation_errors:
                    errors.update(validation_errors)

            # Validate optional entity IDs exist in HA
            for entity_key in (
                "ev_charger_service_entity_id",
                "ev_total_energy_sensor",
            ):
                entity_id = user_input.get(entity_key, "")
                if entity_id and not self.hass.states.get(entity_id):
                    errors[entity_key] = "entity_not_found"

            # Validate notification service if provided
            mobile_service = user_input.get("mobile_notification_service", "").strip()
            if user_input.get("enable_mobile_notifications", False) and mobile_service:
                svc_name = mobile_service.replace("notify.", "").split(".")[-1]
                if not (self.hass.services.has_service("notify", svc_name)
                        or self.hass.services.has_service("rest_command", svc_name)):
                    errors["mobile_notification_service"] = "service_not_found"

            if not errors:
                # (#1214) An emptied field is missing from ``user_input``:
                # recorded as None, or the saved value stays. The page shows
                # ``{**data, **options}``, so a key the options also hold is
                # written there too, or the options copy wins the merge and
                # the saved value comes back.
                updates: dict[str, Any] = {}
                _merge_form_input(self, updates, user_input)
                # a field that was never set is not written as None
                # (#1247) what the user changed here goes into the first
                # charger's own copy too; a service they swapped takes no
                # field names from the one it replaced (#1249)
                dropped = _stale_service_wiring(
                    {"ev_charger_service": shown("ev_charger_service")}, user_input)
                for k in dropped:
                    updates[k] = None
                new_cards = None
                if card0 and not list_only:
                    new_cards = [dict(c) if isinstance(c, dict) else c for c in cards]
                    first = new_cards[cards.index(card0)]
                    for k in _RECONFIGURE_CHARGER_KEYS:
                        if k in updates and updates[k] != shown(k):
                            first[k] = updates[k]
                    for k in dropped:
                        first.pop(k, None)
                updates = {k: v for k, v in updates.items()
                           if v is not None or current_config.get(k) is not None}
                options = dict(reconfigure_entry.options or {})
                options_out = {**options, **{k: v for k, v in updates.items()
                                             if k in options}}
                if new_cards is not None:
                    if "ev_chargers" in options:
                        options_out["ev_chargers"] = new_cards
                    else:
                        updates["ev_chargers"] = new_cards
                return self.async_update_reload_and_abort(
                    reconfigure_entry,
                    data_updates=updates,
                    options=options_out,
                )

        # Get available notification services (notify.* and rest_command.*)
        notify_services = [{"value": "", "label": _flow_text(self, "flow_none", "None")}]
        try:
            services_dict = self.hass.services.async_services()
            if "notify" in services_dict:
                for service in services_dict["notify"].keys():
                    notify_services.append({
                        "value": service,
                        "label": f"notify.{service}"
                    })
            if "rest_command" in services_dict:
                for service in services_dict["rest_command"].keys():
                    notify_services.append({
                        "value": service,
                        "label": f"rest_command.{service}"
                    })
            notify_services[1:] = sorted(notify_services[1:], key=lambda x: x["label"])
        except Exception:
            pass

        trio_fields: dict[str, Any] = {} if list_only else {
            # (#990) an optional entity field takes a suggestion, never
            # default="": HA validates the default too, and "" is not an
            # entity id, so the page could not be saved without both.
            _charger_field(vol.Required(
                "ev_connected_sensor",
                default=shown("ev_connected_sensor") or "",
            ), has_charger, current_config): selector.EntitySelector(
                selector.EntitySelectorConfig(domain=["binary_sensor", "sensor"])
            ),
            _charger_field(vol.Required(
                "ev_charging_sensor",
                default=shown("ev_charging_sensor") or "",
            ), has_charger, current_config): selector.EntitySelector(
                selector.EntitySelectorConfig(domain=["binary_sensor", "sensor"])
            ),
            _charger_field(vol.Required(
                "ev_charging_power_sensor",
                default=shown("ev_charging_power_sensor") or "",
            ), has_charger, current_config): _power_sensor_selector(getattr(self, "hass", None)),
        }
        charger_note = ("\n\n" + _flow_text(
            self, "flow_charger_in_configure",
            "Your EV charger is set up under Configure, not here.")
            if list_only else "")

        return self.async_show_form(
            step_id="reconfigure",
            description_placeholders={"charger_note": charger_note},
            data_schema=vol.Schema({
                **trio_fields,
                # (#1214) a suggestion, never a default: HA refills an
                # emptied field with its default, so it could not be erased
                vol.Optional(
                    "ev_charger_service",
                    description={"suggested_value": shown("ev_charger_service") or None},
                ): selector.TextSelector(
                    selector.TextSelectorConfig(type=selector.TextSelectorType.TEXT)
                ),
                vol.Optional(
                    "ev_charger_service_entity_id",
                    description={"suggested_value": shown("ev_charger_service_entity_id") or None},
                ): selector.EntitySelector(
                    selector.EntitySelectorConfig(domain=["binary_sensor", "number", "sensor", "switch"])
                ),
                vol.Optional(
                    "ev_total_energy_sensor",
                    description={"suggested_value": shown("ev_total_energy_sensor") or None},
                ): selector.EntitySelector(
                    selector.EntitySelectorConfig(domain="sensor", device_class="energy")
                ),
                vol.Optional(
                    "enable_charger_notifications",
                    default=current_config.get("enable_charger_notifications", True),
                ): selector.BooleanSelector(),
                vol.Optional(
                    "enable_mobile_notifications",
                    default=current_config.get("enable_mobile_notifications", False),
                ): selector.BooleanSelector(),
                # (#1214) "None" is the empty value, which HA does not send:
                # a default put the old service back
                vol.Optional(
                    "mobile_notification_service",
                    description={"suggested_value": current_config.get("mobile_notification_service") or None},
                ): selector.SelectSelector(
                    selector.SelectSelectorConfig(
                        options=cast(Any, notify_services),
                        mode=selector.SelectSelectorMode.DROPDOWN
                    )
                ),
            }),
            errors=errors,
        )


# #690 — every config key the options dialog itself OWNS (a form field on
# one of its pages, or a key its steps write into ``self._data`` directly).
# The final save replaces ``entry.options`` wholesale, so any option that is
# NOT in this set — values written by services (``grid_sign_user_flip``),
# dashboard entities (``battery_mode``, ``battery_reserve_soc``,
# ``vacation_mode``, price thresholds, …) or setup helpers — must be carried
# forward, or a config-dialog save silently erases it ("Grid Sign Always
# Changes Back"). Owned keys keep today's semantics: present in the submitted
# form = new value, omitted = cleared. tests/test_690_options_carry_forward.py
# recomputes this set from the flow source, so a new form field that isn't
# added here fails CI.
OPTIONS_FLOW_OWNED_KEYS = frozenset({
    # (#819) which solar-forecast integration SEM reads
    "solar_forecast_source",
    "action",
    "battery_assist_max_power",
    "battery_assist_min_surplus",
    "battery_auto_start_soc",
    "battery_buffer_soc",
    "battery_capacity_kwh",
    "battery_charge_platform",
    "battery_charge_scheduler_enabled",
    "battery_cycle_cost",
    "battery_discharge_control_entity",
    # (#1089) the per-battery discharge limits, one page per battery
    "battery_discharge_control_entities",
    # (#1166) the pack's own end-of-charge level, read only — shared, and
    # one per battery on the per-battery page
    "battery_charge_end_soc_entity",
    "battery_charge_end_soc_entities",
    # (#1358) the inverter's own end-of-discharge level, read only
    "battery_discharge_end_soc_entity",
    "battery_operating_mode_entity",
    "battery_discharge_protection_enabled",
    "battery_force_charge_negative_price",
    "battery_max_charge_power_w",
    "inverter_ac_limit_w",
    "battery_max_discharge_power",
    "battery_max_target_soc",
    "battery_min_deficit_kwh",
    "battery_pessimism_weight",
    "battery_precharge_trigger_hour",
    "battery_prefer_consecutive_window",
    "battery_priority_soc",
    "battery_replan_interval_min",
    "battery_roundtrip_efficiency",
    "charger_name",
    "charger_to_remove",
    "daily_ev_target",
    "daily_ev_target_max",
    "demand_charge_rate",
    "departure_calendar_entity",  # (#1087)
    "deye_actuation_enabled",
    "deye_battery_voltage_entity",
    "deye_battery_voltage_max_age_s",
    "deye_bms_max_charge_current_a",
    "deye_charge_current_entity",
    "deye_force_charge_work_mode",
    "deye_grid_charge_switch",
    "deye_max_charge_current_a",
    "deye_max_discharge_power",
    "deye_observer_mode",
    "deye_program_control",
    "deye_program_groups",
    "deye_work_mode_battery_first_option",
    "deye_work_mode_control",
    "deye_system_work_mode_control",
    "deye_system_work_mode_entity",
    "deye_system_work_mode_selling_option",
    "deye_system_work_mode_zero_ct_option",
    "deye_system_work_mode_zero_load_option",
    "deye_work_mode_entity",
    "deye_work_mode_load_first_option",
    "dynamic_feedin_entity",
    "dynamic_forecast_entity",
    "dynamic_tariff_entity",
    # (#1088) the grid CO2 intensity sensor
    "grid_co2_entity",
    # (#1082) the outdoor temperature (a sensor or a weather entity)
    "outdoor_temperature_entity",
    "electricity_export_rate",
    "electricity_import_rate",
    "electricity_off_peak_rate",
    "emergency_peak_level",
    "enable_charger_notifications",
    "enable_mobile_notifications",
    "ev_battery_may_assist",
    "ev_battery_capacity_kwh",
    "ev_charge_mode_entity",
    "ev_charge_mode_start",
    "ev_charge_mode_stop",
    "ev_charger_efficiency",
    "ev_charger_service",
    "ev_charger_service_entity_id",
    "ev_chargers",
    "ev_charging_power_sensor",
    "ev_charging_sensor",
    "ev_connected_sensor",
    "ev_current_control_entity",
    "ev_current_sensor",
    "ev_kwh_per_100km",
    "ev_min_current",
    "ev_phase_switch_entity",
    "ev_phase_switch_value_1p",
    "ev_phase_switch_value_3p",
    "ev_phase_switching_enabled",
    "finish_by_departure",
    "ev_start_stop_entity",
    "ev_surplus_priority",
    "ev_target_soc",
    "ev_target_soc_max",
    "ev_total_energy_sensor",
    "export_limit_entity",
    "grid_import_surcharge",
    # (#1077) what a kWh is worth: tax, VAT, markup, the feed-in fee
    "tariff_value_preset", "import_price_basis", "import_markup",
    "import_energy_tax", "import_vat_percent", "feed_in_fee_model",
    "feed_in_fee", "feed_in_fee_tiers",
    # (#1090) stop exporting below this export value
    "export_value_threshold",
    "grid_sign_invert",
    "heat_pump_boost_offset",
    "heat_pump_climate_entity",
    "heat_pump_invert_sg_ready",
    "heat_pump_step_down",   # (#1323)
    "heat_pump_max_setpoint",
    "heat_pump_power_sensor",
    "heat_pump_priority",
    "heat_pump_relay1_entity",
    "heat_pump_relay2_entity",
    "heat_pump_relay1_on_value",
    "heat_pump_relay1_off_value",
    "heat_pump_relay2_on_value",
    "heat_pump_relay2_off_value",
    "heat_pump_sg_ready_service",
    "heat_pump_sg_ready_service_data",
    "heat_pump_sg_ready_state_entity",
    # (#812) the pump's own tariff and meter
    "heat_pump_tariff_rate", "heat_pump_tariff_entity", "heat_pump_tariff_meter",
    "heat_pump_temperature_sensor",
    "heat_pump_energy_sensor",
    "heat_pump_heat_energy_sensor",   # (#1081) the heat meter
    "heat_pump_rated_power",
    "heat_pump_force_on_threshold",
    "heat_pumps",
    "load_management_enabled",
    "minimum_solar_power",
    "mobile_notification_service",
    "name",
    "peak_limit_unlimited",
    # (#1021) the grid operator's relay and its limit
    "shed_signal_entity",
    "shed_signal_limit",
    "phase_guard_enabled",
    "phase_guard_enforcement_enabled",
    "phase_guard_notifications_enabled",
    "phase_guard_recovery_margin_a",
    "phase_guard_recovery_cycles",
    "phase_guard_topology",
    "phase_guard_grid_limit_a",
    "phase_guard_inverter_limit_a",
    "phase_guard_max_age_s",
    "phase_guard_phase_count",
    "phase_guard_grid_l1_current_entity",
    "phase_guard_grid_l2_current_entity",
    "phase_guard_grid_l3_current_entity",
    "phase_guard_grid_l1_power_entity",
    "phase_guard_grid_l2_power_entity",
    "phase_guard_grid_l3_power_entity",
    "phase_guard_grid_l1_voltage_entity",
    "phase_guard_grid_l2_voltage_entity",
    "phase_guard_grid_l3_voltage_entity",
    "phase_guard_inverter_l1_current_entity",
    "phase_guard_inverter_l2_current_entity",
    "phase_guard_inverter_l3_current_entity",
    "pv_string_names",
    "target_peak_limit",
    "tariff_classification_mode",
    "tariff_mode",
    # (#1040) the Schedule helper Calendar mode reads its times from
    "tariff_schedule_entity",
    "update_interval",
    "vehicle_min_current",
    "vehicle_range_entity",
    "vehicle_soc_entity",
    "warning_peak_level",
})



def _suggest_battery_mode_entity(hass: HomeAssistant) -> str | None:
    """(#915) The inverter's operating-policy selector, for ANY brand.

    #845 hardcoded Huawei's three option labels because the entity id is
    localised and only the vocabulary is stable. That reasoning was right and
    applied to one brand; the roster carries the same vocabulary for every
    integration that publishes one — GoodWe's ``eco/general/backup/off_grid``,
    Sessy's ``api/eco/nom/idle``, EG4's ``normal/standby``. Huawei stays first
    so a Huawei install behaves exactly as it did.
    """
    hard = _suggest_select_with_options(hass, [
        "maximise_self_consumption", "fully_fed_to_grid", "time_of_use_luna2000",
    ])
    if hard:
        return hard
    try:
        from .consts import integration_roster as _r
        vocab = getattr(_r, "ROLE_VOCAB", {}) or {}
    except Exception:  # noqa: BLE001 — a prior is never load-bearing
        return None
    for domain in sorted(vocab):
        found = _suggest_select_from_roster(hass, domain, "battery_strategy")
        if found:
            return found
    return None


def _suggest_select_with_options(hass: HomeAssistant, labels: tuple[Any, Any, Any] | list[Any]) -> str | None:
    """(#827, 2.1 audit) The select entity whose options contain ALL the
    given labels — the Deye System Work Mode selector identifies itself by
    its vocabulary, whatever the integration named the entity. Detection,
    not asking: the user confirms a prefilled picker instead of hunting."""
    want = [str(x).strip() for x in labels if str(x or "").strip()]
    if len(want) < 3 or hass is None:
        return None
    try:
        for st in hass.states.async_all("select"):
            opts = st.attributes.get("options") or []
            if all(w in opts for w in want) \
                    and not is_sem_entity(hass, st.entity_id):  # (#1103)
                return st.entity_id
    except Exception:  # noqa: BLE001 — a suggestion never breaks a form
        return None
    return None

def _value_number(key: str, unit: str) -> NumberSelector:
    """(#1077) A value field's box, its range from ``consts/bounds.py`` and
    its unit from the house currency. HA's selector refuses a step below
    0.001, and a Dutch tax of 0.0916 needs four places: "any" takes it."""
    kwargs = {**BOUNDS[key].selector_kwargs("box"), "unit_of_measurement": unit}
    if kwargs["step"] < 0.001:
        kwargs["step"] = "any"
    return selector.NumberSelector(selector.NumberSelectorConfig(**cast(Any, kwargs)))


class OptionsFlowHandler(config_entries.OptionsFlow):
    """Handle options flow for Solar Energy Management."""

    def __init__(self, config_entry: config_entries.ConfigEntry) -> None:
        """Initialize options flow.

        On HA 2024.12+ the framework auto-injects `self.config_entry` via
        a property on the OptionsFlow base — explicitly assigning it raises
        a deprecation warning. We just initialise our own state.
        """
        self._data: dict[str, Any] = {}
        # (#990) saved values of a page this dialog skipped — kept as they are
        self._unshown: dict[str, Any] = {}
        # (#1089) which battery's discharge-limit page is showing
        self._battery_limit_idx = 0
        # (#1204) the battery order the draft's per-battery lists were read
        # in; ``_battery_lists_read`` once they are in the draft
        self._battery_lists_read = False
        self._battery_read_units: Any = None

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Manage the options.

        (#990) The dialog is one chain, and its first page is the primary
        charger — three REQUIRED fields. Since the slim install (#442) a home
        may own no charger at all, and Home Assistant will not submit a page
        with a required field empty. That home could never get past page
        one, so every setting behind it (tariff, loads, heat pumps, battery,
        notifications) had no way in (@damiano75: "I can't fill any field,
        if I click to send button nothing happens"). A home with no charger
        starts on the charger menu instead, where Continue and "Add an EV
        charger" are each one click. "No charger" is ``has_managed_charger``
        — the same answer the EV tab and the welcome text use.
        """
        saved = {**self.config_entry.data, **self.config_entry.options}
        # (#1054) A half-filled primary (a name and one counter, from an
        # older detection) meets the same wall #990 did: its page has
        # required fields it cannot fill, so the dialog could not get past
        # page one — nor reach "Remove a charger". Open on the list then.
        _cards = [c for c in (saved.get("ev_chargers") or []) if isinstance(c, dict)]
        _half_primary = bool(_cards) and not all(
            _cards[0].get(k) for k in EV_REQUIRED_SENSORS)
        if has_managed_charger(saved) and not _half_primary:
            return await self.async_step_ev_charger()
        # The skipped page must change nothing. The final save replaces
        # ``entry.options`` wholesale (#690), so a key this page owns that is
        # missing from the draft would drop out of options and un-cover
        # whatever ``entry.data`` holds for it — the class-101 resurrection.
        # Keep each of the page's saved values as it is, apart from the
        # draft: later pages read the draft for their defaults, and a saved
        # ``None`` there is a default voluptuous rejects (#73).
        page_keys = {str(k) for k in self._ev_charger_schema(saved).schema}
        options: Mapping[str, Any]
        options = self.config_entry.options or cast("dict[str, Any]", {})
        self._unshown = {k: options[k] for k in page_keys if k in options}
        self._data["ev_chargers"] = _draft_list(self, "ev_chargers")
        return await self.async_step_ev_charger_menu()

    def _discovered_pv_strings(self) -> dict[str, Any]:
        """(#566) Live coordinator's discovered PV-string slot->source map.

        Same source the ``pv_naming`` step reads; used by the charger menu to
        decide whether to offer the "Rename PV strings" shortcut. Empty when
        the coordinator/reader isn't up or fewer than 2 strings were found.
        """
        coordinator = _running_coordinator(self.config_entry)
        reader = getattr(coordinator, "_sensor_reader", None)
        return dict(getattr(reader, "_pv_strings", {}) or {})

    @staticmethod
    def _cfg(config: dict[str, Any], key: str, fallback: Any) -> Any:
        """Null-safe config lookup.

        ``dict.get(key, fallback)`` returns ``None`` when the key exists
        with value ``None``.  Voluptuous rejects ``None`` as a default
        for NumberSelector / BooleanSelector, causing the form to crash
        with HTTP 400 (#73).  This helper treats ``None`` the same as
        missing.
        """
        v = config.get(key)
        return fallback if v is None else v

    async def async_step_ev_charger(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle EV charger options (primary charger)."""
        errors: dict[str, str] = {}

        if user_input is not None:
            # #735 — the only place the percent the user sees becomes the
            # fraction everything downstream books with. Converted before the
            # two writes below so both copies carry the same number. The
            # membership test is for raw options-flow POSTs that omit the
            # field; a form submit always carries it (vol.Optional default).
            if "ev_charger_efficiency" in user_input:
                user_input = {
                    **user_input,
                    "ev_charger_efficiency": _efficiency_from_percent(
                        user_input["ev_charger_efficiency"]
                    ),
                }
            # (#1249) the service as the page showed it, before the merge
            _saved = {**self.config_entry.data, **self.config_entry.options,
                      **self._data}
            _first = (_draft_list(self, "ev_chargers") or [{}])[0]
            _before = {"ev_charger_service": (
                _first["ev_charger_service"] if "ev_charger_service" in _first
                else _saved.get("ev_charger_service"))}
            # Update both flat keys and ev_chargers[0] (#112)
            _merge_form_input(self, self._data, user_input)
            ev_chargers = _draft_list(self, "ev_chargers")
            if ev_chargers:
                _was = dict(ev_chargers[0])
                _merge_form_input(self, ev_chargers[0], user_input)
                _mark_owner_values(_was, user_input, ev_chargers[0])
                _drop_stale_service_wiring(_before, user_input, ev_chargers[0])
            else:
                # (#1421) the flat-key charger setup runs as ``ev_charger``
                # keeps it; after the last charger was removed it is a new one
                ev_chargers = [{"id": _first_charger_id(self),
                                "name": "EV Charger", **user_input}]
            # the flat keys are the fallback of the charger's own copy: None
            # (not a delete) so a copy in entry.data does not show through
            for k in _stale_service_wiring(_before, user_input):
                if _saved.get(k) is not None:
                    self._data[k] = None
            self._data["ev_chargers"] = ev_chargers
            return await self.async_step_ev_charger_menu()

        current_config = {**self.config_entry.data, **self.config_entry.options}
        # (#883) The primary charger's slider tunables — target_soc,
        # target_soc_max, daily_ev_target[_max], ev_kwh_per_100km, battery
        # capacity — live PER-CHARGER in ev_chargers[0]: that is the store the
        # EV card writes via persist_per_charger_option, and the number.py
        # entities + coordinator SOC paths read it first. The flat
        # ``ev_target_soc`` etc. keys are a legacy mirror the sliders NEVER
        # touch, so they go stale the moment a user drags a card slider. This
        # form both READS (defaults) and, on submit, WRITES ev_chargers[0];
        # sourcing a default from the stale flat mirror silently wrote it back
        # over the slider value — ``setdefault`` here let the flat mirror win,
        # resetting charger 0's Min charge target to the flat default (100%) on
        # every options save while charger 2 (edited via the per-charger step,
        # which reads the charger dict) was spared. So ev_chargers[0] must
        # OVERRIDE the flat value, not defer to it (dual-storage class 19).
        # (Flat-only knobs like ev_charger_efficiency, which this same form
        # writes to both copies, stay in sync either way — the override is a
        # no-op for them.)
        ev_chargers = current_config.get("ev_chargers", [])
        if ev_chargers:
            for k, v in ev_chargers[0].items():
                if k not in ("id", "name") and v is not None:
                    current_config[k] = v
        return self.async_show_form(
            step_id="ev_charger",
            data_schema=self._ev_charger_schema(current_config),
            errors=errors
        )

    def _ev_charger_schema(self, current_config: dict[str, Any]) -> vol.Schema:
        """The primary charger page — one builder, so ``async_step_init``
        can name the keys this page owns without a second list (#990)."""
        _c: Callable[[str, Any], Any]
        _c = lambda key, fb: self._cfg(current_config, key, fb)

        def _opt(key: str) -> Any | None:
            v = current_config.get(key)
            return v if v is not None else None

        return vol.Schema({
            vol.Required(
                "ev_connected_sensor",
                default=current_config.get("ev_connected_sensor") or ""
            ): selector.EntitySelector(
                selector.EntitySelectorConfig(domain=["binary_sensor", "sensor"])
            ),
            vol.Required(
                "ev_charging_sensor",
                default=current_config.get("ev_charging_sensor") or ""
            ): selector.EntitySelector(
                selector.EntitySelectorConfig(domain=["binary_sensor", "sensor"])
            ),
            vol.Required(
                "ev_charging_power_sensor",
                default=current_config.get("ev_charging_power_sensor") or ""
            ): selector.EntitySelector(
                selector.EntitySelectorConfig(domain="sensor")
            ),
            # (#1214) a suggestion, never a default: HA refills an emptied
            # field with its default, so it could not be erased
            vol.Optional(
                "ev_charger_service",
                description={"suggested_value": _opt("ev_charger_service") or None},
            ): selector.TextSelector(
                selector.TextSelectorConfig(type=selector.TextSelectorType.TEXT)
            ),
            vol.Optional(
                "ev_charger_service_entity_id",
                description={"suggested_value": _opt("ev_charger_service_entity_id")},
            ): selector.EntitySelector(
                selector.EntitySelectorConfig(domain=["binary_sensor", "number", "sensor", "switch"])
            ),
            vol.Optional(
                "ev_total_energy_sensor",
                description={"suggested_value": _opt("ev_total_energy_sensor")},
            ): selector.EntitySelector(
                selector.EntitySelectorConfig(domain="sensor")
            ),
            # Vehicle SOC fields — moved here from the install flow.
            # Only meaningful when a vehicle SOC sensor is exposed in HA;
            # see issues #97 and #98.
            vol.Optional(
                "vehicle_soc_entity",
                description={"suggested_value": _opt("vehicle_soc_entity")},
            ): selector.EntitySelector(
                selector.EntitySelectorConfig(domain="sensor", device_class="battery")
            ),
            vol.Optional(
                "ev_battery_capacity_kwh",
                default=_c("ev_battery_capacity_kwh", 40),
            ): bounds_selector("ev_battery_capacity_kwh", mode="box"),
            # #735 — AC metered → DC in the pack. Sits next to capacity
            # because the two are read together: the estimate is
            # ``delivered kWh × efficiency ÷ capacity``. The band matches
            # what the detector will accept, in percent (see
            # ``_efficiency_as_percent``); offering a value the booking
            # then discards would be a setting that silently does nothing.
            vol.Optional(
                "ev_charger_efficiency",
                default=_efficiency_as_percent(
                    current_config.get("ev_charger_efficiency")
                ),
            ): selector.NumberSelector(
                selector.NumberSelectorConfig(
                    min=50, max=100, step=1, unit_of_measurement="%", mode=cast(Any, "box")
                )
            ),
            # Optional real range sensor; else range is derived from
            # SOC × capacity ÷ consumption (kWh/100km) (#245).
            vol.Optional(
                "vehicle_range_entity",
                description={"suggested_value": _opt("vehicle_range_entity")},
            ): selector.EntitySelector(
                selector.EntitySelectorConfig(domain="sensor", device_class="distance")
            ),
            vol.Optional(
                "ev_kwh_per_100km",
                default=_c("ev_kwh_per_100km", 18),
            ): bounds_selector("ev_kwh_per_100km", mode="box"),
            vol.Optional(
                "ev_target_soc",
                default=_c("ev_target_soc", 80),
            ): selector.NumberSelector(
                selector.NumberSelectorConfig(
                    min=0, max=100, step=5, unit_of_measurement="%", mode=cast(Any, "slider")
                )
            ),
            # Optional solar ceiling (Max): surplus charges up to this, then
            # stops. Defaults to full (100) = charge freely from sun (#245).
            vol.Optional(
                "daily_ev_target_max",
                default=_c("daily_ev_target_max", 100),
            ): bounds_selector("daily_ev_target_max", mode="slider"),
            vol.Optional(
                "ev_target_soc_max",
                default=_c("ev_target_soc_max", 100),
            ): selector.NumberSelector(
                selector.NumberSelectorConfig(
                    min=0, max=100, step=5, unit_of_measurement="%", mode=cast(Any, "slider")
                )
            ),
        })

    async def async_step_ev_charger_menu(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Multi-charger menu: add another charger or continue (#112)."""
        if user_input is not None:
            action = user_input.get("action", "continue")
            if action == "add_charger":
                return await self.async_step_ev_charger_add()
            if action == "remove_charger":
                return await self.async_step_ev_charger_remove()
            if action == "rename_pv":
                # (#566) direct shortcut to PV-string naming — otherwise it's
                # only reachable 7 forms deep via "Continue".
                self._pv_naming_return = "menu"
                return await self.async_step_pv_naming()
            if action.startswith("edit_charger:"):
                self._edit_charger_id = action.split(":", 1)[1]
                return await self.async_step_ev_charger_edit()
            return await self.async_step_settings()

        ev_chargers = self._data.get("ev_chargers", [])
        charger_count = len(ev_chargers)

        # Show charger list + options
        options = [
            {"value": "continue", "label": _flow_text(self, "flow_continue_chargers",
                                                      "Continue ({count} chargers set up)",
                                                      count=charger_count)},
        ]
        # Edit option per charger
        for _ci, c in enumerate(ev_chargers):
            options.append(
                {"value": f"edit_charger:{c['id']}",
                 "label": _flow_text(self, "flow_edit_item", "Edit: {name}",
                                     name=charger_display_name(getattr(self, "hass", None), c, _ci))},
            )
        # (#990) a home with no charger now opens on this menu — "another"
        # would be wrong for its first one
        options.append({"value": "add_charger",
                        "label": _flow_text(self, "flow_add_charger", "Add another EV charger")
                        if charger_count else
                        _flow_text(self, "flow_add_first_charger", "Add an EV charger")})
        if charger_count > 1:
            options.append(
                {"value": "remove_charger",
                 "label": _flow_text(self, "flow_remove_charger", "Remove a charger")},
            )
        # (#566) Direct entry point to PV-string naming when ≥2 strings exist —
        # so it's discoverable, not buried at the end of the settings chain.
        if len(self._discovered_pv_strings()) >= 2:
            options.append(
                {"value": "rename_pv",
                 "label": _flow_text(self, "flow_rename_pv", "Rename PV strings")},
            )

        return self.async_show_form(
            step_id="ev_charger_menu",
            data_schema=vol.Schema({
                vol.Required("action", default="continue"): selector.SelectSelector(
                    selector.SelectSelectorConfig(
                        options=cast(Any, options),
                        mode=selector.SelectSelectorMode.LIST,
                    )
                ),
            }),
        )

    async def async_step_ev_charger_add(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Add an additional EV charger (#112)."""
        errors: dict[str, str] = {}
        note = await _option_note(getattr(self, "hass", None))
        _typed: dict[str, Any] = {}

        # (#1412) a value the phase switch number cannot take: ask again,
        # with what was typed still in the form
        if user_input is not None:
            if _phase_switch_values_misfit(
                    getattr(self, "hass", None), {}, user_input):
                errors["base"] = "phase_switch_value_out_of_range"
                _typed = dict(user_input)
                _typed["name"] = _typed.pop("charger_name", None)
                user_input = None

        if user_input is not None:
            ev_chargers = list(self._data.get("ev_chargers", []))
            idx = len(ev_chargers)
            charger_name = user_input.pop("charger_name", f"EV Charger {idx + 1}")
            # (#990) The position is unique only while the list grows:
            # remove charger 2 of 3 and ``ev_charger_{len}`` is the id the
            # last one already has — two chargers, one device id. (#1421)
            # Nor any id a charger ever had: one removed in this dialog, or
            # before (SEM's store keeps its sessions, its car estimate and
            # its counters under that id).
            new_charger = {
                "id": _new_unit_id(self, CHARGERS, ev_chargers, start=idx),
                "name": charger_name,
                **user_input,
            }
            _carry_hidden_wiring(getattr(self, "_add_discovered", None) or {},
                                 user_input, new_charger)
            ev_chargers.append(new_charger)
            self._data["ev_chargers"] = ev_chargers
            _LOGGER.info("Added EV charger '%s' (total: %d)", charger_name, len(ev_chargers))
            return await self.async_step_ev_charger_menu()

        # Auto-discover additional chargers
        from .hardware_detection import discover_all_ev_chargers_from_registry
        all_discovered: list[Any]
        all_discovered = discover_all_ev_chargers_from_registry(self.hass)
        # Offer only a box the user does NOT already have — see
        # ``_charger_already_installed`` for why the fingerprint is the
        # entities and not ``_device_id``.
        installed = self._data.get("ev_chargers", [])
        new_discoveries = [
            c for c in all_discovered if not _charger_already_installed(c, installed)
        ]
        suggestions: dict[str, Any]
        suggestions = new_discoveries[0] if new_discoveries else cast("dict[str, Any]", {})
        self._add_discovered = dict(suggestions)
        # (#804 B4c) detection may carry a threshold-model phase-switch
        # SUGGESTION (Zaptec: the installation's 3→1 current). Feed the
        # entity AND its values into the form's suggested values — the user
        # still confirms; nothing is auto-configured.
        _sps = suggestions.get("_suggested_phase_switch")
        if isinstance(_sps, dict):
            suggestions.setdefault("ev_phase_switch_entity", _sps.get("entity"))
            suggestions.setdefault("ev_phase_switch_value_1p", _sps.get("value_1p"))
            suggestions.setdefault("ev_phase_switch_value_3p", _sps.get("value_3p"))
        if _typed:
            suggestions = {**suggestions,
                           **{k: v for k, v in _typed.items() if v is not None}}

        return self.async_show_form(
            step_id="ev_charger_add",
            data_schema=vol.Schema({
                vol.Required(
                    "charger_name",
                    default=suggestions.get("name") or charger_display_name(
                        getattr(self, "hass", None), {},
                        len(self._data.get("ev_chargers", []))),  # (#1053)
                ): selector.TextSelector(),
                vol.Required(
                    "ev_connected_sensor",
                    default=suggestions.get("ev_connected_sensor", ""),
                ): selector.EntitySelector(
                    selector.EntitySelectorConfig(domain=["binary_sensor", "sensor"])
                ),
                vol.Required(
                    "ev_charging_sensor",
                    default=suggestions.get("ev_charging_sensor", ""),
                ): selector.EntitySelector(
                    selector.EntitySelectorConfig(domain=["binary_sensor", "sensor"])
                ),
                vol.Required(
                    "ev_charging_power_sensor",
                    default=suggestions.get("ev_charging_power_sensor", ""),
                ): _power_sensor_selector(getattr(self, "hass", None)),
                vol.Optional(
                    "ev_current_control_entity",
                    description={"suggested_value": suggestions.get("ev_current_control_entity")},
                ): selector.EntitySelector(
                    selector.EntitySelectorConfig(domain="number")
                ),
                # (#1214) a suggestion: a default refills an emptied field
                vol.Optional(
                    "ev_charger_service",
                    description={"suggested_value": suggestions.get("ev_charger_service") or None},
                ): selector.TextSelector(),
                vol.Optional(
                    "ev_charger_service_entity_id",
                    description={"suggested_value": suggestions.get("ev_charger_service_entity_id")},
                ): selector.EntitySelector(
                    selector.EntitySelectorConfig(domain=["binary_sensor", "number", "sensor", "switch"])
                ),
                # #627 (bug class 30): ``__init__.py`` reads all four keys
                # below off the per-charger dict and ``hardware_detection``
                # auto-fills them for several brands — but none had an
                # editable surface, so a wrong or missing auto-detect could
                # not be corrected, and a charger ADDED after install never
                # got them at all. The reported symptom: a box that keeps
                # its contactor closed at 0 A had no way to be told to open.
                vol.Optional(
                    "ev_start_stop_entity",
                    description={"suggested_value": suggestions.get("ev_start_stop_entity")},
                ): selector.EntitySelector(
                    selector.EntitySelectorConfig(domain=["switch", "button"])
                ),
                vol.Optional(
                    "ev_current_sensor",
                    description={"suggested_value": suggestions.get("ev_current_sensor")},
                ): selector.EntitySelector(
                    selector.EntitySelectorConfig(domain="sensor", device_class="current")
                ),
                vol.Optional(
                    "ev_charge_mode_entity",
                    description={"suggested_value": suggestions.get("ev_charge_mode_entity")},
                ): selector.EntitySelector(
                    selector.EntitySelectorConfig(domain="select")
                ),
                vol.Optional(
                    "ev_charge_mode_start",
                    description={"suggested_value": _option_text(suggestions.get("ev_charge_mode_start"), zero_unset=True)},
                ): _option_field(getattr(self, "hass", None), suggestions.get("ev_charge_mode_entity"), suggestions.get("ev_charge_mode_start"), note),
                vol.Optional(
                    "ev_charge_mode_stop",
                    description={"suggested_value": _option_text(suggestions.get("ev_charge_mode_stop"), zero_unset=True)},
                ): _option_field(getattr(self, "hass", None), suggestions.get("ev_charge_mode_entity"), suggestions.get("ev_charge_mode_stop"), note),
                # (#804 Phase A) The entity that PERFORMS a 1/3-phase switch
                # when the hardware has one (go-e's psm select, KEBA
                # X-series number, openWB switch). Named, never inferred
                # (evcc #30143). Observe-only until Phase B.
                vol.Optional(
                    "ev_phase_switch_entity",
                    description={"suggested_value": suggestions.get("ev_phase_switch_entity")},
                ): selector.EntitySelector(
                    selector.EntitySelectorConfig(domain=[
                        "select", "number", "switch",
                        "input_select", "input_number", "input_boolean",
                    ])
                ),
                # The 1p/3p positions in the entity's own vocabulary.
                # Required for a select (its option strings are the
                # device's language — never guessed); number defaults to
                # 1/3 and switch to off/on when left empty.
                # (#804, 2.1 audit) The gate that wakes phase switching. It
                # shipped with NO user interface — a 2.0 user lost the phase
                # row and could not turn it back on. Default off; one line of
                # copy says why (the label's description).
                vol.Optional(
                    "ev_phase_switching_enabled",
                    default=False,
                ): selector.BooleanSelector(),
                # (#1308) after the night end, keep charging to the departure
                vol.Optional(
                    "finish_by_departure",
                    default=False,
                ): selector.BooleanSelector(),
                vol.Optional(
                    "ev_phase_switch_value_1p",
                    description={"suggested_value": _option_text(suggestions.get("ev_phase_switch_value_1p"), zero_unset=True)},
                ): _option_field(getattr(self, "hass", None), suggestions.get("ev_phase_switch_entity"), suggestions.get("ev_phase_switch_value_1p"), note),
                vol.Optional(
                    "ev_phase_switch_value_3p",
                    description={"suggested_value": _option_text(suggestions.get("ev_phase_switch_value_3p"), zero_unset=True)},
                ): _option_field(getattr(self, "hass", None), suggestions.get("ev_phase_switch_entity"), suggestions.get("ev_phase_switch_value_3p"), note),
                # #604: ONE priority axis — the unified device-priority list
                # (#576). Shed order under peak is the reverse list walk
                # (#470: higher list number sheds first), so there is no
                # separate shed slider.
                vol.Optional(
                    "ev_surplus_priority",
                    default=5,
                ): selector.NumberSelector(
                    selector.NumberSelectorConfig(min=1, max=10, step=1, mode=cast(Any, "slider"))
                ),
                # (#885) May the home battery be spent on THIS charger?
                # Defaults to the install-wide answer; can only restrict.
                vol.Optional(
                    "ev_battery_may_assist",
                    description={"suggested_value": True},
                ): selector.BooleanSelector(),
                # Per-charger night charging settings (#193)
                vol.Optional(
                    "daily_ev_target",
                    default=self._data.get("daily_ev_target", 10),
                ): bounds_selector("daily_ev_target", mode="slider"),
                # Solar ceiling (Max): surplus charges up to this, then stops.
                # Default full (100) = charge freely from sun (#245).
                vol.Optional(
                    "daily_ev_target_max",
                    default=self._data.get("daily_ev_target_max", 100),
                ): bounds_selector("daily_ev_target", mode="slider"),
                vol.Optional(
                    "ev_min_current",
                    default=self._data.get("ev_min_current", 6),
                ): selector.NumberSelector(
                    selector.NumberSelectorConfig(
                        min=1, max=16, step=1,
                        unit_of_measurement="A", mode=cast(Any, "slider"),
                    )
                ),
                # Per-charger vehicle SOC entity (#193)
                vol.Optional(
                    "vehicle_soc_entity",
                    description={"suggested_value": suggestions.get("vehicle_soc_entity")},
                ): selector.EntitySelector(
                    selector.EntitySelectorConfig(domain="sensor")
                ),
                # Optional real range sensor; else range is derived from
                # SOC × capacity ÷ consumption (kWh/100km) (#245, #384).
                vol.Optional(
                    "vehicle_range_entity",
                    description={"suggested_value": suggestions.get("vehicle_range_entity")},
                ): selector.EntitySelector(
                    selector.EntitySelectorConfig(domain="sensor", device_class="distance")
                ),
                vol.Optional(
                    "ev_kwh_per_100km",
                    default=self._data.get("ev_kwh_per_100km", 18),
                ): bounds_selector("ev_kwh_per_100km", mode="box"),
                # (#1087) the departure the calendar names, when there is
                # one — wins over the weekday table while it is ahead.
                # Clearable: no default, so an emptied field goes back to
                # the weekday table rather than staying "set to nothing".
                vol.Optional(
                    "departure_calendar_entity",
                    description={"suggested_value":
                                self._data.get("departure_calendar_entity")},
                ): selector.EntitySelector(
                    selector.EntitySelectorConfig(domain="calendar")
                ),
                # Per-charger SOC target (#215): Min floor + Max solar ceiling (#245)
                vol.Optional(
                    "ev_target_soc",
                    default=self._data.get("ev_target_soc", 80),
                ): selector.NumberSelector(
                    selector.NumberSelectorConfig(
                        min=0, max=100, step=5,
                        unit_of_measurement="%", mode=cast(Any, "slider"),
                    )
                ),
                vol.Optional(
                    "ev_target_soc_max",
                    default=self._data.get("ev_target_soc_max", 100),
                ): selector.NumberSelector(
                    selector.NumberSelectorConfig(
                        min=0, max=100, step=5,
                        unit_of_measurement="%", mode=cast(Any, "slider"),
                    )
                ),
                vol.Optional(
                    "ev_battery_capacity_kwh",
                    default=self._data.get("ev_battery_capacity_kwh", 40),
                ): bounds_selector("ev_battery_capacity_kwh", mode="box"),
            }),
            errors=errors,
        )

    async def async_step_ev_charger_edit(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Edit an existing EV charger's configuration (#130)."""
        errors: dict[str, str] = {}
        note = await _option_note(getattr(self, "hass", None))
        charger_id = getattr(self, '_edit_charger_id', None)
        ev_chargers = list(self._data.get("ev_chargers", []))
        charger = next((c for c in ev_chargers if c.get("id") == charger_id), None)

        if not charger:
            return await self.async_step_ev_charger_menu()

        # (#1412) a value the phase switch number cannot take: nothing is
        # saved, and the form comes back with what was typed
        if user_input is not None:
            _merged = dict(charger)
            _merge_form_input(self, _merged, dict(user_input))
            if _phase_switch_values_misfit(
                    getattr(self, "hass", None), charger, _merged):
                errors["base"] = "phase_switch_value_out_of_range"
                _merged["name"] = user_input.get(
                    "charger_name", charger.get("name"))
                _merged.pop("charger_name", None)
                charger = _merged          # for the form only; not the list's row
                user_input = None

        if user_input is not None:
            # Update charger with new values
            charger_name = user_input.pop("charger_name", charger.get("name", "EV Charger"))
            _before = dict(charger)
            _merge_form_input(self, charger, user_input)
            _mark_owner_values(_before, user_input, charger)
            _drop_stale_service_wiring(_before, user_input, charger)
            charger["name"] = charger_name
            self._data["ev_chargers"] = ev_chargers
            _LOGGER.info("Updated EV charger '%s'", charger_name)
            return await self.async_step_ev_charger_menu()

        return self.async_show_form(
            step_id="ev_charger_edit",
            data_schema=vol.Schema({
                vol.Required(
                    "charger_name",
                    default=charger_display_name(getattr(self, "hass", None), charger),  # (#1053)
                ): selector.TextSelector(),
                vol.Required(
                    "ev_connected_sensor",
                    default=charger.get("ev_connected_sensor", ""),
                ): selector.EntitySelector(
                    selector.EntitySelectorConfig(domain=["binary_sensor", "sensor"])
                ),
                vol.Required(
                    "ev_charging_sensor",
                    default=charger.get("ev_charging_sensor", ""),
                ): selector.EntitySelector(
                    selector.EntitySelectorConfig(domain=["binary_sensor", "sensor"])
                ),
                vol.Required(
                    "ev_charging_power_sensor",
                    default=charger.get("ev_charging_power_sensor", ""),
                ): selector.EntitySelector(
                    selector.EntitySelectorConfig(domain="sensor")
                ),
                vol.Optional(
                    "ev_current_control_entity",
                    description={"suggested_value": charger.get("ev_current_control_entity")},
                ): selector.EntitySelector(
                    selector.EntitySelectorConfig(domain="number")
                ),
                # (#1214) a suggestion: a default refills an emptied field
                vol.Optional(
                    "ev_charger_service",
                    description={"suggested_value": charger.get("ev_charger_service") or None},
                ): selector.TextSelector(),
                vol.Optional(
                    "ev_charger_service_entity_id",
                    description={"suggested_value": charger.get("ev_charger_service_entity_id")},
                ): selector.EntitySelector(
                    selector.EntitySelectorConfig(domain=["binary_sensor", "number", "sensor", "switch"])
                ),
                # #627 — see async_step_ev_charger_add for the why.
                vol.Optional(
                    "ev_start_stop_entity",
                    description={"suggested_value": charger.get("ev_start_stop_entity")},
                ): selector.EntitySelector(
                    selector.EntitySelectorConfig(domain=["switch", "button"])
                ),
                vol.Optional(
                    "ev_current_sensor",
                    description={"suggested_value": charger.get("ev_current_sensor")},
                ): selector.EntitySelector(
                    selector.EntitySelectorConfig(domain="sensor", device_class="current")
                ),
                vol.Optional(
                    "ev_charge_mode_entity",
                    description={"suggested_value": charger.get("ev_charge_mode_entity")},
                ): selector.EntitySelector(
                    selector.EntitySelectorConfig(domain="select")
                ),
                vol.Optional(
                    "ev_charge_mode_start",
                    description={"suggested_value": _option_text(charger.get("ev_charge_mode_start"), zero_unset=True)},
                ): _option_field(getattr(self, "hass", None), charger.get("ev_charge_mode_entity"), charger.get("ev_charge_mode_start"), note),
                vol.Optional(
                    "ev_charge_mode_stop",
                    description={"suggested_value": _option_text(charger.get("ev_charge_mode_stop"), zero_unset=True)},
                ): _option_field(getattr(self, "hass", None), charger.get("ev_charge_mode_entity"), charger.get("ev_charge_mode_stop"), note),
                # (#804 Phase A) See async_step_ev_charger_add for the why.
                vol.Optional(
                    "ev_phase_switch_entity",
                    description={"suggested_value": charger.get("ev_phase_switch_entity")},
                ): selector.EntitySelector(
                    selector.EntitySelectorConfig(domain=[
                        "select", "number", "switch",
                        "input_select", "input_number", "input_boolean",
                    ])
                ),
                vol.Optional(
                    "ev_phase_switching_enabled",
                    default=bool(charger.get("ev_phase_switching_enabled", False)),
                ): selector.BooleanSelector(),
                vol.Optional(
                    "finish_by_departure",
                    default=bool(charger.get("finish_by_departure", False)),
                ): selector.BooleanSelector(),
                vol.Optional(
                    "ev_phase_switch_value_1p",
                    description={"suggested_value": _option_text(charger.get("ev_phase_switch_value_1p"), zero_unset=True)},
                ): _option_field(getattr(self, "hass", None), charger.get("ev_phase_switch_entity"), charger.get("ev_phase_switch_value_1p"), note),
                vol.Optional(
                    "ev_phase_switch_value_3p",
                    description={"suggested_value": _option_text(charger.get("ev_phase_switch_value_3p"), zero_unset=True)},
                ): _option_field(getattr(self, "hass", None), charger.get("ev_phase_switch_entity"), charger.get("ev_phase_switch_value_3p"), note),
                # #604: ONE priority axis — the unified device-priority list
                # (#576). Lower number = charges first on surplus; shed
                # order under peak is the reverse list walk (#470: higher
                # list number sheds first). The legacy per-charger
                # ``ev_shed_priority`` slider is retired.
                vol.Optional(
                    "ev_surplus_priority",
                    default=charger.get("ev_surplus_priority", 5),
                ): selector.NumberSelector(
                    selector.NumberSelectorConfig(min=1, max=10, step=1, mode=cast(Any, "slider"))
                ),
                # (#885) May the HOME BATTERY be spent on this charger?
                # Loads have had a per-device opt-in since #620; chargers
                # had one fleet-wide switch, so a two-charger install could
                # not say "the garage may, the guest charger may not".
                # Defaults to the install-wide answer — this can only
                # RESTRICT, never override a battery the user has already
                # declared off-limits to cars.
                # ``description=`` not ``default=``: a voluptuous default is
                # PERSISTED on submit, which would bake an explicit True into
                # every charger the first time anyone opened this page and
                # quietly destroy the "unset inherits the install answer"
                # contract in _battery_may_assist_ev.
                vol.Optional(
                    "ev_battery_may_assist",
                    description={
                        "suggested_value": charger.get("ev_battery_may_assist", True)},
                ): selector.BooleanSelector(),
                # Per-charger night charging settings (#193)
                vol.Optional(
                    "daily_ev_target",
                    default=charger.get("daily_ev_target", self._data.get("daily_ev_target", 10)),
                ): bounds_selector("daily_ev_target", mode="slider"),
                # Optional solar ceiling (Max): surplus charges up to this, then
                # stops. Defaults to full (100) = charge freely from sun (#245).
                vol.Optional(
                    "daily_ev_target_max",
                    default=charger.get("daily_ev_target_max", 100),
                ): bounds_selector("daily_ev_target", mode="slider"),
                vol.Optional(
                    "ev_min_current",
                    default=charger.get("ev_min_current", self._data.get("ev_min_current", 6)),
                ): selector.NumberSelector(
                    selector.NumberSelectorConfig(
                        min=1, max=16, step=1,
                        unit_of_measurement="A", mode=cast(Any, "slider"),
                    )
                ),
                # Per-vehicle handshake-floor minimum (ADR 0010 #3, #440).
                # Optional; defaults to whatever ``ev_min_current`` is set to.
                # Lets users record per-car constraints (e.g. Renault Zoe ~9 A
                # handshake floor) without raising the SEM-side floor that
                # other chargers in a multi-charger fleet might want at 6 A.
                # Effective floor at the decision layer is
                # ``max(ev_min_current, vehicle_min_current or 0)``.
                vol.Optional(
                    "vehicle_min_current",
                    description={"suggested_value": charger.get("vehicle_min_current")},
                ): selector.NumberSelector(
                    selector.NumberSelectorConfig(
                        min=1, max=32, step=1,
                        unit_of_measurement="A", mode=cast(Any, "slider"),
                    )
                ),
                # Per-charger vehicle SOC entity (#193)
                vol.Optional(
                    "vehicle_soc_entity",
                    description={"suggested_value": charger.get("vehicle_soc_entity")},
                ): selector.EntitySelector(
                    selector.EntitySelectorConfig(domain="sensor")
                ),
                # Optional real range sensor; else range is derived from
                # SOC × capacity ÷ consumption (kWh/100km) (#245, #384).
                vol.Optional(
                    "vehicle_range_entity",
                    description={"suggested_value": charger.get("vehicle_range_entity")},
                ): selector.EntitySelector(
                    selector.EntitySelectorConfig(domain="sensor", device_class="distance")
                ),
                vol.Optional(
                    "ev_kwh_per_100km",
                    default=charger.get("ev_kwh_per_100km", self._data.get("ev_kwh_per_100km", 18)),
                ): bounds_selector("ev_kwh_per_100km", mode="box"),
                # (#1087) see the add step's own field for the reasoning.
                vol.Optional(
                    "departure_calendar_entity",
                    description={"suggested_value":
                                charger.get("departure_calendar_entity")},
                ): selector.EntitySelector(
                    selector.EntitySelectorConfig(domain="calendar")
                ),
                # Per-charger SOC target (#215)
                vol.Optional(
                    "ev_target_soc",
                    default=charger.get("ev_target_soc", self._data.get("ev_target_soc", 80)),
                ): selector.NumberSelector(
                    selector.NumberSelectorConfig(
                        min=0, max=100, step=5,
                        unit_of_measurement="%", mode=cast(Any, "slider"),
                    )
                ),
                vol.Optional(
                    "ev_target_soc_max",
                    default=charger.get("ev_target_soc_max", 100),
                ): selector.NumberSelector(
                    selector.NumberSelectorConfig(
                        min=0, max=100, step=5,
                        unit_of_measurement="%", mode=cast(Any, "slider"),
                    )
                ),
                vol.Optional(
                    "ev_battery_capacity_kwh",
                    default=charger.get("ev_battery_capacity_kwh", self._data.get("ev_battery_capacity_kwh", 40)),
                ): bounds_selector("ev_battery_capacity_kwh", mode="box"),
            }),
            errors=errors,
        )

    def _prune_removed_chargers_from_data(self) -> None:
        """(#1054 follow-up) ``entry.data.ev_chargers`` keeps what setup
        wrote; this dialog saves to options. A charger removed here must
        leave data too: the start-up heal unions the two stores by id and
        would restore it on the next reload (weindler's go-e came back after
        every remove)."""
        if "ev_chargers" not in self._data or getattr(self, "hass", None) is None:
            return
        keep = {c.get("id") for c in (self._data.get("ev_chargers") or [])
                if isinstance(c, dict)}
        data_list = (self.config_entry.data or cast("dict[str, Any]", {})).get("ev_chargers")
        if not isinstance(data_list, list):
            return
        pruned = [c for c in data_list
                  if not isinstance(c, dict) or c.get("id") in keep]
        if len(pruned) == len(data_list):
            return
        self.hass.config_entries.async_update_entry(
            self.config_entry,
            data={**(self.config_entry.data or cast("dict[str, Any]", {})), "ev_chargers": pruned})

    def _without_flat_wiring_of_removed_first(self, new_options: dict[str, Any]) -> dict[str, Any]:
        """(#1154) A first charger removed in this dialog takes its flat keys
        along. The setup wizard copied its wiring there and the builder lets
        the first charger fill a gap from them, so the next charger — first
        now — read the removed box's power and set its current. Cleared in
        ``entry.data`` too: the options merge would show its copy."""
        if getattr(self, "hass", None) is None:
            return new_options
        saved = {**(self.config_entry.data or cast("dict[str, Any]", {})), **(self.config_entry.options or cast("dict[str, Any]", {}))}
        from .charger_refs import first_card
        was = first_card(saved.get("ev_chargers"))
        now = first_card(new_options.get("ev_chargers"))
        if was is None or (now is not None and now.get("id") == was.get("id")):
            return new_options
        from . import _drop_flat_wiring_of_a_removed_first
        flat = _drop_flat_wiring_of_a_removed_first(
            self.hass, self.config_entry, new_options.get("ev_chargers"),
            options=new_options,
            why=f"Removed charger '{was.get('id')}'")
        if flat is None:
            return new_options
        if flat["data"] != dict(self.config_entry.data or {}):
            self.hass.config_entries.async_update_entry(
                self.config_entry, data=flat["data"])
        return cast("dict[str, Any]", flat["options"])

    async def async_step_ev_charger_remove(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Remove an EV charger (#112)."""
        if user_input is not None:
            remove_id = user_input.get("charger_to_remove")
            ev_chargers = [c for c in self._data.get("ev_chargers", []) if c.get("id") != remove_id]
            self._data["ev_chargers"] = ev_chargers
            _LOGGER.info("Removed EV charger '%s' (remaining: %d)", remove_id, len(ev_chargers))
            return await self.async_step_ev_charger_menu()

        ev_chargers = self._data.get("ev_chargers", [])
        # Don't allow removing the last charger, nor a working primary (the
        # flat keys mirror it, #112). (#1054 round 3) A half-filled primary
        # IS removable: an old detection's card sat first, so the only
        # charger this list offered was weindler's working go-e.
        removable = [(_ci, c) for _ci, c in enumerate(ev_chargers)
                     if isinstance(c, dict) and c.get("id")
                     and (_ci > 0 or not charger_is_complete(c))]
        if len(ev_chargers) < 2 or not removable:
            return await self.async_step_ev_charger_menu()

        options = [{"value": c["id"],
                    "label": charger_display_name(getattr(self, "hass", None), c, _ci)}
                   for _ci, c in removable]

        return self.async_show_form(
            step_id="ev_charger_remove",
            data_schema=vol.Schema({
                vol.Required("charger_to_remove"): selector.SelectSelector(
                    selector.SelectSelectorConfig(
                        options=cast(Any, options),
                        mode=selector.SelectSelectorMode.DROPDOWN,
                    )
                ),
            }),
        )

    async def async_step_settings(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """SOC Zone Strategy — battery thresholds for the 4-zone model."""
        errors: dict[str, str] = {}

        if user_input is not None:
            _merge_form_input(self, self._data, user_input)
            self._battery_limit_idx = 0
            return await self.async_step_settings_battery_limit()

        current_config = {**self.config_entry.data, **self.config_entry.options}

        _c: Callable[[str, Any], Any]
        _c = lambda key, fb: self._cfg(current_config, key, fb)
        return self.async_show_form(
            step_id="settings",
            data_schema=vol.Schema({
                vol.Optional(
                    "battery_priority_soc",
                    default=_c("battery_priority_soc", DEFAULT_BATTERY_PRIORITY_SOC),
                ): bounds_selector("battery_priority_soc", mode="slider"),
                vol.Optional(
                    "battery_buffer_soc",
                    default=_c("battery_buffer_soc", DEFAULT_BATTERY_BUFFER_SOC),
                ): bounds_selector("battery_buffer_soc", mode="slider"),
                vol.Optional(
                    "battery_auto_start_soc",
                    default=_c("battery_auto_start_soc", DEFAULT_BATTERY_AUTO_START_SOC),
                ): bounds_selector("battery_auto_start_soc", mode="slider"),
                vol.Optional(
                    "battery_capacity_kwh",
                    default=_c("battery_capacity_kwh", DEFAULT_BATTERY_CAPACITY_KWH),
                ): bounds_selector("battery_capacity_kwh", mode="slider"),
                vol.Optional(
                    "battery_assist_max_power",
                    default=_c("battery_assist_max_power", _c("super_charger_power", DEFAULT_BATTERY_ASSIST_MAX_POWER)),
                ): selector.NumberSelector(
                    # #689: 25 kW ceiling (was 10 kW) — matches the charge-power
                    # slider; a Flexboss 21 discharges 12 kW, parallel stacks more.
                    selector.NumberSelectorConfig(min=1000, max=25000, step=500, unit_of_measurement="W", mode=cast(Any, "slider"))
                ),
                vol.Optional(
                    "battery_assist_min_surplus",
                    default=_c("battery_assist_min_surplus", DEFAULT_BATTERY_ASSIST_MIN_SURPLUS),
                ): selector.NumberSelector(
                    selector.NumberSelectorConfig(min=0, max=5000, step=100, unit_of_measurement="W", mode=cast(Any, "slider"))
                ),
                vol.Optional(
                    "battery_discharge_protection_enabled",
                    default=_c("battery_discharge_protection_enabled", DEFAULT_BATTERY_DISCHARGE_PROTECTION_ENABLED),
                ): selector.BooleanSelector(),
                vol.Optional(
                    "battery_max_discharge_power",
                    default=_c("battery_max_discharge_power", DEFAULT_BATTERY_MAX_DISCHARGE_POWER),
                ): selector.NumberSelector(
                    # #689: 25 kW ceiling (was 10 kW) — see battery_assist_max_power.
                    selector.NumberSelectorConfig(min=500, max=25000, step=250, unit_of_measurement="W", mode=cast(Any, "slider"))
                ),
                vol.Optional(
                    "battery_discharge_control_entity",
                    description={"suggested_value": current_config.get("battery_discharge_control_entity") or None},
                ): selector.EntitySelector(selector.EntitySelectorConfig(domain="number")),
                # (#1166) Read only: the level at which the inverter itself
                # stops charging. Force charge ends at it when it is below
                # 90 %. SEM never writes this entity.
                vol.Optional(
                    "battery_charge_end_soc_entity",
                    description={"suggested_value": current_config.get("battery_charge_end_soc_entity") or None},
                ): selector.EntitySelector(selector.EntitySelectorConfig(
                    domain=["number", "sensor", "input_number"])),
                # (#1358) Read only: the level at which the inverter itself
                # stops discharging. The night plan never counts the battery
                # below it. SEM never writes this entity.
                vol.Optional(
                    "battery_discharge_end_soc_entity",
                    description={"suggested_value": current_config.get("battery_discharge_end_soc_entity") or None},
                ): selector.EntitySelector(selector.EntitySelectorConfig(
                    domain=["number", "sensor", "input_number"])),
                # (#845) Observe-only: the inverter's operating-policy
                # selector, WATCHED never written. Prefilled by vocabulary
                # (the Huawei selector identifies itself by its options),
                # cleared = no watch.
                vol.Optional(
                    "battery_operating_mode_entity",
                    description={"suggested_value": (
                        current_config.get("battery_operating_mode_entity")
                        or _suggest_battery_mode_entity(self.hass))},
                ): selector.EntitySelector(selector.EntitySelectorConfig(domain="select")),
                # #352 — Enphase + a handful of other installs report
                # grid power with +import / -export polarity (opposite
                # of SEM's convention). The Energy-Dashboard-counter
                # auto-detect can't always stabilise on these (counters
                # tick at coarse intervals). This toggle is the manual
                # escape hatch: when ON, the raw read is negated and
                # auto-detect is bypassed.
                vol.Optional(
                    "grid_sign_invert",
                    default=_c("grid_sign_invert", False),
                ): selector.BooleanSelector(),
            }),
            errors=errors,
        )

    def _battery_slugs(self) -> tuple[str, ...]:
        """(#1089) The batteries that have their own controls (``b1`` …).

        The same answer the per-battery mode and reserve controls are built
        from (``battery_control_slugs``, captured at setup). Empty on a
        one-battery install, and when SEM is not loaded.
        """
        coordinator = _running_coordinator(self.config_entry)
        return captured_battery_control_slugs(coordinator) or ()

    def _battery_draft_follows(self) -> bool:
        """(#1204) The batteries changed while the dialog is open: each
        battery's draft slots go to its place today, and the next pages and
        the save follow today's order. A battery the pages never showed keeps
        its own slots. True when the order changed."""
        if not self._battery_lists_read:
            return False
        saved = {**self.config_entry.data, **self.config_entry.options}
        today = saved.get(BATTERY_SLOT_UNITS_KEY)
        if not isinstance(today, list) or today == self._battery_read_units:
            return False
        self._data.update(lists_in_current_order(
            self._data, self._battery_read_units, saved))
        self._battery_read_units = list(today)
        return True

    def _battery_label_source(self, idx: int, slug: str) -> str:
        """(#1089) The sensor that tells the user which battery ``slug`` is:
        its Energy-Dashboard power sensor, else SEM's own one.

        (#1204) The battery whose slot the page edits: its place in the order
        the draft's lists were read in, while that order is known."""
        read = self._battery_read_units
        if (isinstance(read, list) and idx < len(read)
                and isinstance(read[idx], str) and read[idx]):
            return cast(str, read[idx])
        coordinator = _running_coordinator(self.config_entry)
        reader = getattr(coordinator, "_sensor_reader", None)
        ed = getattr(reader, "_energy_dashboard_config", None)
        sources = battery_units(ed)   # (#1171) two-sensor batteries too
        if idx < len(sources) and isinstance(sources[idx], str) and sources[idx]:
            return sources[idx]
        return f"sensor.sem_battery_{slug}_power"

    async def async_step_settings_battery_limit(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """(#1089) One discharge-limit entity per battery — one page each.

        SEM limits each battery through its own slot of
        ``battery_discharge_control_entities`` (idx-aligned with the
        per-battery mode and reserve, #523), but this dialog only had the one
        shared field. Two Sessys, one picked: SEM limited the first and the
        second kept discharging into the car. An empty slot uses the shared
        entity from the page before (``_per_battery_config``).

        One page per battery, so any number of batteries fits one labelled
        field. A home without per-battery controls skips it, and the saved
        list stays as it is.
        """
        list_key = "battery_discharge_control_entities"
        # (#1166) the same page carries each pack's own end-of-charge level
        end_key = "battery_charge_end_soc_entities"
        if not self._battery_lists_read:
            # (#1204) The lists and the battery order they are in, read once
            # together.
            self._battery_lists_read = True
            saved: Any
            saved = self.config_entry.options or cast("dict[str, Any]", {})
            self._battery_read_units = saved.get(BATTERY_SLOT_UNITS_KEY)
            for key in (list_key, end_key):
                if key not in self._data and isinstance(saved.get(key), list):
                    self._data[key] = _draft_list(self, key)
        slugs = self._battery_slugs()
        idx = self._battery_limit_idx
        if user_input is not None:
            # The page's fields are THIS battery's
            # ``battery_discharge_control_entity`` and
            # ``battery_charge_end_soc_entity`` — the keys
            # ``_per_battery_config`` hands it — so they go into the list
            # slots, never the shared keys. Absent from the reply = emptied.
            def _slot(lk: str, field: str) -> list[Any]:
                slots = _draft_list(self, lk)
                while len(slots) <= idx:
                    slots.append(None)
                slots[idx] = user_input.get(field) or None
                return slots
            self._data["battery_discharge_control_entities"] = _slot(
                list_key, "battery_discharge_control_entity")
            self._data["battery_charge_end_soc_entities"] = _slot(
                end_key, "battery_charge_end_soc_entity")
            idx += 1
            self._battery_limit_idx = idx
        # (#1204) The answer above is for the page shown, in the order it
        # was shown in. After a change the pages start again from the first
        # battery, each showing what was answered for it: places moved, so
        # going on by number would show one battery twice and skip another.
        if self._battery_draft_follows():
            idx = self._battery_limit_idx = 0
        if len(slugs) < 2:
            # Skipped (or SEM reloaded with fewer batteries mid-dialog): the
            # keys are owned, so the saved lists must reach the final save.
            saved = (self.config_entry.options or cast("dict[str, Any]", {})).get(list_key)
            if saved is not None:
                self._data.setdefault("battery_discharge_control_entities",
                                      list(saved) if isinstance(saved, list) else saved)
            saved = (self.config_entry.options or cast("dict[str, Any]", {})).get(end_key)
            if saved is not None:
                self._data.setdefault("battery_charge_end_soc_entities",
                                      list(saved) if isinstance(saved, list) else saved)
            return await self.async_step_settings_ev()
        pages = len(slugs)
        read = self._battery_read_units
        if isinstance(read, list) and read:
            # (#1204) a page per battery the lists are kept for, also while
            # the reload after a change is due
            pages = min(pages, len(read))
        if idx >= pages:
            return await self.async_step_settings_ev()

        limits = _draft_list(self, list_key)
        current = limits[idx] if idx < len(limits) else None
        ends = _draft_list(self, end_key)
        current_end = ends[idx] if idx < len(ends) else None
        return self.async_show_form(
            step_id="settings_battery_limit",
            data_schema=vol.Schema({
                vol.Optional(
                    "battery_discharge_control_entity",
                    description={"suggested_value": current or None},
                ): selector.EntitySelector(selector.EntitySelectorConfig(domain="number")),
                vol.Optional(
                    "battery_charge_end_soc_entity",
                    description={"suggested_value": current_end or None},
                ): selector.EntitySelector(selector.EntitySelectorConfig(
                    domain=["number", "sensor", "input_number"])),
            }),
            description_placeholders={
                "battery": slugs[idx].upper(),
                "sensor": self._battery_label_source(idx, slugs[idx]),
            },
        )

    async def async_step_settings_ev(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """EV charging, solar and observer-mode settings."""
        if user_input is not None:
            _merge_form_input(self, self._data, user_input)
            return await self.async_step_settings_phase_guard_topology()

        current_config = {**self.config_entry.data, **self.config_entry.options}
        _c: Callable[[str, Any], Any]
        _c = lambda key, fb: self._cfg(current_config, key, fb)

        return self.async_show_form(
            step_id="settings_ev",
            data_schema=vol.Schema({
                vol.Optional(
                    "daily_ev_target",
                    default=_c("daily_ev_target", DEFAULT_DAILY_EV_TARGET),
                ): bounds_selector("daily_ev_target", mode="slider"),
                vol.Optional(
                    "minimum_solar_power",
                    default=_c("minimum_solar_power", DEFAULT_MIN_SOLAR_POWER),
                ): selector.NumberSelector(
                    selector.NumberSelectorConfig(min=0, max=5000, step=100, unit_of_measurement="W", mode=cast(Any, "slider"))
                ),
                # (#1213) observer_mode lives on the setup page and as
                # switch.sem_observer_mode; one home, not three.
                vol.Optional(
                    "export_limit_entity",
                    description={"suggested_value": current_config.get("export_limit_entity") or None},
                ): selector.EntitySelector(
                    selector.EntitySelectorConfig(domain=["number", "sensor", "select"])
                ),
            }),
        )

    async def async_step_settings_phase_guard_topology(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Choose which electrical lanes need independent phase protection."""
        if user_input is not None:
            topology = user_input["phase_guard_topology"]
            user_input["phase_guard_phase_count"] = int(
                user_input.get("phase_guard_phase_count", 3)
            )
            _merge_form_input(self, self._data, user_input)
            self._data["phase_guard_enabled"] = topology != "disabled"
            if topology == "disabled":
                return await self.async_step_settings_tariff()
            return await self.async_step_settings_phase_guard()

        current_config = {
            **self.config_entry.data,
            **self.config_entry.options,
            **self._data,
        }
        topology = current_config.get("phase_guard_topology")
        if topology not in {"disabled", "grid_only", "hybrid_load_port"}:
            topology = "disabled"

        return self.async_show_form(
            step_id="settings_phase_guard_topology",
            data_schema=vol.Schema({
                vol.Required(
                    "phase_guard_topology",
                    default=topology,
                ): selector.SelectSelector(
                    selector.SelectSelectorConfig(
                        options=[
                            "disabled",
                            "grid_only",
                            "hybrid_load_port",
                        ],
                        translation_key="phase_guard_topology",
                        mode=selector.SelectSelectorMode.DROPDOWN,
                    )
                ),
                vol.Required(
                    "phase_guard_phase_count",
                    default=str(self._cfg(current_config, "phase_guard_phase_count", 3)),
                ): selector.SelectSelector(
                    selector.SelectSelectorConfig(
                        options=["1", "3"],
                        mode=selector.SelectSelectorMode.DROPDOWN,
                    )
                ),
            }),
        )

    async def async_step_settings_phase_guard(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Map per-phase sensors for the selected electrical topology."""
        if user_input is not None:
            _merge_form_input(self, self._data, user_input)
            return await self.async_step_settings_tariff()

        current_config = {
            **self.config_entry.data,
            **self.config_entry.options,
            **self._data,
        }
        topology = current_config.get(
            "phase_guard_topology", DEFAULT_PHASE_GUARD_TOPOLOGY
        )
        try:
            phase_count = int(current_config.get("phase_guard_phase_count", 3))
        except (TypeError, ValueError):
            phase_count = 3
        if phase_count not in {1, 3}:
            phase_count = 3
        from .coordinator.phase_current_discovery import (
            discover_grid_phase_current_entities,
        )

        discovered_currents = {}
        if not any(
            current_config.get(f"phase_guard_grid_l{phase}_current_entity")
            for phase in range(1, phase_count + 1)
        ):
            # (#1103) SEM's own phase-current sensors are not the meter's.
            discovered_currents = discover_grid_phase_current_entities(
                [st for st in self.hass.states.async_all("sensor")
                 if not is_sem_entity(self.hass, st.entity_id)],
                phase_count=phase_count,
            )

        fields: dict[Any, Any] = {
            vol.Optional(
                "phase_guard_enforcement_enabled",
                default=self._cfg(
                    current_config, "phase_guard_enforcement_enabled", False
                ),
            ): selector.BooleanSelector(),
            vol.Optional(
                "phase_guard_notifications_enabled",
                default=self._cfg(
                    current_config, "phase_guard_notifications_enabled", True
                ),
            ): selector.BooleanSelector(),
            vol.Optional(
                "phase_guard_recovery_margin_a",
                default=self._cfg(
                    current_config, "phase_guard_recovery_margin_a", 2.0
                ),
            ): selector.NumberSelector(
                selector.NumberSelectorConfig(
                    min=0.5,
                    max=10.0,
                    step=0.5,
                    unit_of_measurement="A",
                    mode=cast(Any, "box"),
                )
            ),
            vol.Optional(
                "phase_guard_recovery_cycles",
                default=self._cfg(
                    current_config, "phase_guard_recovery_cycles", 3
                ),
            ): selector.NumberSelector(
                selector.NumberSelectorConfig(
                    min=1,
                    max=12,
                    step=1,
                    mode=cast(Any, "box"),
                )
            ),
            vol.Optional(
                "phase_guard_grid_limit_a",
                default=self._cfg(current_config, "phase_guard_grid_limit_a", 16.0),
            ): selector.NumberSelector(
                selector.NumberSelectorConfig(
                    min=1.0,
                    max=63.0,
                    step=0.5,
                    unit_of_measurement="A",
                    mode=cast(Any, "box"),
                )
            ),
            vol.Optional(
                "phase_guard_max_age_s",
                default=self._cfg(current_config, "phase_guard_max_age_s", 30.0),
            ): selector.NumberSelector(
                selector.NumberSelectorConfig(
                    min=5.0,
                    max=300.0,
                    step=5.0,
                    unit_of_measurement="s",
                    mode=cast(Any, "box"),
                )
            ),
        }
        sensor_selector = selector.EntitySelector(
            selector.EntitySelectorConfig(domain="sensor")
        )
        fields.update({
            vol.Optional(
                "phase_guard_grid_l1_current_entity",
                description={
                    "suggested_value": _suggest_discovered(
                        current_config, discovered_currents,
                        "phase_guard_grid_l1_current_entity",
                    )
                },
            ): sensor_selector,
            vol.Optional(
                "phase_guard_grid_l2_current_entity",
                description={
                    "suggested_value": _suggest_discovered(
                        current_config, discovered_currents,
                        "phase_guard_grid_l2_current_entity",
                    )
                },
            ): sensor_selector,
            vol.Optional(
                "phase_guard_grid_l3_current_entity",
                description={
                    "suggested_value": _suggest_discovered(
                        current_config, discovered_currents,
                        "phase_guard_grid_l3_current_entity",
                    )
                },
            ): sensor_selector,
            vol.Optional(
                "phase_guard_grid_l1_power_entity",
                description={"suggested_value": current_config.get("phase_guard_grid_l1_power_entity") or None},
            ): sensor_selector,
            vol.Optional(
                "phase_guard_grid_l2_power_entity",
                description={"suggested_value": current_config.get("phase_guard_grid_l2_power_entity") or None},
            ): sensor_selector,
            vol.Optional(
                "phase_guard_grid_l3_power_entity",
                description={"suggested_value": current_config.get("phase_guard_grid_l3_power_entity") or None},
            ): sensor_selector,
            vol.Optional(
                "phase_guard_grid_l1_voltage_entity",
                description={"suggested_value": current_config.get("phase_guard_grid_l1_voltage_entity") or None},
            ): sensor_selector,
            vol.Optional(
                "phase_guard_grid_l2_voltage_entity",
                description={"suggested_value": current_config.get("phase_guard_grid_l2_voltage_entity") or None},
            ): sensor_selector,
            vol.Optional(
                "phase_guard_grid_l3_voltage_entity",
                description={"suggested_value": current_config.get("phase_guard_grid_l3_voltage_entity") or None},
            ): sensor_selector,
        })
        if phase_count == 1:
            fields = {
                marker: value
                for marker, value in fields.items()
                if "_l2_" not in marker.schema and "_l3_" not in marker.schema
            }

        if topology == "hybrid_load_port":
            fields[
                vol.Optional(
                    "phase_guard_inverter_limit_a",
                    default=self._cfg(
                        current_config, "phase_guard_inverter_limit_a", 16.0
                    ),
                )
            ] = selector.NumberSelector(
                selector.NumberSelectorConfig(
                    min=1.0,
                    max=63.0,
                    step=0.5,
                    unit_of_measurement="A",
                    mode=cast(Any, "box"),
                )
            )
            fields.update({
                vol.Optional(
                    "phase_guard_inverter_l1_current_entity",
                    description={"suggested_value": current_config.get("phase_guard_inverter_l1_current_entity") or None},
                ): sensor_selector,
                vol.Optional(
                    "phase_guard_inverter_l2_current_entity",
                    description={"suggested_value": current_config.get("phase_guard_inverter_l2_current_entity") or None},
                ): sensor_selector,
                vol.Optional(
                    "phase_guard_inverter_l3_current_entity",
                    description={"suggested_value": current_config.get("phase_guard_inverter_l3_current_entity") or None},
                ): sensor_selector,
            })
            if phase_count == 1:
                fields = {
                    marker: value
                    for marker, value in fields.items()
                    if "_l2_" not in marker.schema and "_l3_" not in marker.schema
                }

        topology_summary = (
            "grid and inverter Load/EPS output"
            if topology == "hybrid_load_port"
            else "grid supply"
        )
        return self.async_show_form(
            step_id="settings_phase_guard",
            data_schema=vol.Schema(fields),
            description_placeholders={"topology": topology_summary},
        )

    async def async_step_settings_tariff(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Tariff & Advanced settings."""
        errors: dict[str, str] = {}
        if user_input is not None:
            # The surcharge field is hidden outside dynamic mode, but it is
            # still an options-flow-owned key. Preserve an existing value
            # while static/calendar is selected so a temporary mode switch
            # cannot silently erase the user's dynamic-tariff configuration.
            current_config = {
                **self.config_entry.data,
                **self.config_entry.options,
            }
            # (#1040) Calendar mode had no field for its times, so it ran
            # at the off-peak price all day and found no cheap hours. The
            # times now come from a Schedule helper; refuse the mode
            # without one, unless a hand-written schedule already exists.
            if (
                user_input.get("tariff_mode") == "calendar"
                and not user_input.get("tariff_schedule_entity")
            ):
                legacy = current_config.get("tariff_schedule") or {}
                if not (isinstance(legacy, dict) and (
                        legacy.get("rules") or legacy.get("schedule_entity"))):
                    errors["tariff_schedule_entity"] = "calendar_needs_schedule"
            if (
                user_input.get("tariff_mode") != "dynamic"
                and "grid_import_surcharge" not in user_input
                and "grid_import_surcharge" in current_config
            ):
                user_input["grid_import_surcharge"] = current_config[
                    "grid_import_surcharge"
                ]
            # Auto-detect dynamic tariff provider entity if mode=dynamic
            if user_input.get("tariff_mode") == "dynamic" and not user_input.get("dynamic_tariff_entity"):
                # Shared candidate matcher (#485 K5): the flow used to
                # keep its own pattern subset, which drifted from the
                # runtime provider's detection (it missed Octopus and
                # Amber despite the dropdown label promising them).
                from .tariff.tariff_provider import DynamicTariffProvider
                # (#1051) ENTSO-e is left to the runtime, which pairs its
                # current-price sensor with the one carrying the curve.
                entsoe = DynamicTariffProvider.entsoe_entity_ids(self.hass)
                for state in self.hass.states.async_all("sensor"):
                    eid = state.entity_id
                    if eid in entsoe:
                        continue
                    if DynamicTariffProvider.is_price_entity_candidate(eid) \
                            and not is_sem_entity(self.hass, eid):  # (#1103)
                        user_input["dynamic_tariff_entity"] = eid
                        _LOGGER.info("Auto-detected dynamic tariff entity: %s", eid)
                        break
            # (#1122) An unsaved off-peak rate is SHOWN as the import rate,
            # and HA sends every shown field back. Left as shown, it is not
            # a price the user entered: keep it unsaved, so it follows the
            # import rate instead of freezing the old one as a cheap night.
            _shown = _unsaved_off_peak_shown(current_config)
            if (_shown is not None
                    and user_input.get("electricity_off_peak_rate") is not None
                    and float(user_input["electricity_off_peak_rate"]) == float(_shown)):
                user_input.pop("electricity_off_peak_rate")
            # (#1077) A preset fills the fields it owns; a hand-changed one
            # of those fields makes the preset "custom". Same rule as the
            # card's path through set_option.
            user_input = apply_value_preset(user_input, current_config)
            # (#1077) An all-in price adds nothing, so a markup, tax or VAT
            # beside it would be ignored. Refuse it; the user picks the basis.
            if basis_contradiction({**current_config, **user_input}):
                errors["import_price_basis"] = "value_needs_spot_basis"
            if not errors:
                _merge_form_input(self, self._data, user_input)
                return await self.async_step_load_management()

        # On a refused save, show the page as the user left it — a field
        # they emptied stays empty instead of refilling from storage.
        left = dict(user_input or {})
        if user_input is not None:
            shown = (getattr(self, "cur_step", None) or {}).get("data_schema")
            for key in _clearable_keys(shown):
                left.setdefault(key, None)
        current_config = {**self.config_entry.data, **self.config_entry.options,
                          **left}
        _c: Callable[[str, Any], Any]
        _c = lambda key, fb: self._cfg(current_config, key, fb)
        currency = self.hass.config.currency or "EUR"

        return self.async_show_form(
            step_id="settings_tariff",
            data_schema=vol.Schema({
                vol.Optional(
                    "tariff_mode",
                    default=_c("tariff_mode", "static"),
                ): selector.SelectSelector(
                    selector.SelectSelectorConfig(
                        options=["static", "dynamic", "calendar"],
                        translation_key="tariff_mode",
                        mode=selector.SelectSelectorMode.DROPDOWN,
                    )
                ),
                # (#1040) The times Calendar mode runs on. The provider
                # has read a Schedule helper since #25, but no field ever
                # wrote it, so the mode could not be set up at all.
                vol.Optional(
                    "tariff_schedule_entity",
                    description={"suggested_value": current_config.get("tariff_schedule_entity")},
                ): selector.EntitySelector(
                    selector.EntitySelectorConfig(domain="schedule")
                ),
                vol.Optional(
                    "dynamic_tariff_entity",
                    description={"suggested_value": current_config.get("dynamic_tariff_entity")},
                ): selector.EntitySelector(
                    selector.EntitySelectorConfig(domain="sensor")
                ),
                vol.Optional(
                    "dynamic_forecast_entity",
                    description={"suggested_value": current_config.get("dynamic_forecast_entity")},
                ): selector.EntitySelector(
                    selector.EntitySelectorConfig(domain=["sensor", "event"])
                ),
                vol.Optional(
                    "dynamic_feedin_entity",
                    description={"suggested_value": current_config.get("dynamic_feedin_entity")},
                ): selector.EntitySelector(
                    selector.EntitySelectorConfig(domain="sensor")
                ),
                # (#1088) The grid's CO2 intensity. Optional: SEM finds a
                # sensor by its unit (g or kg CO2 per kWh); pick one only when
                # it found the wrong one or none.
                vol.Optional(
                    "grid_co2_entity",
                    description={"suggested_value": current_config.get("grid_co2_entity")},
                ): selector.EntitySelector(
                    selector.EntitySelectorConfig(domain="sensor")
                ),
                # (#1082) The temperature outside. Optional: SEM finds an
                # outdoor thermometer by what it says about itself, else it
                # uses the weather entity. Pick one only when it chose wrong.
                vol.Optional(
                    "outdoor_temperature_entity",
                    description={"suggested_value": current_config.get("outdoor_temperature_entity")},
                ): selector.EntitySelector(
                    selector.EntitySelectorConfig(domain=["sensor", "weather"])
                ),
                # (#819) WHICH solar forecast integration SEM reads.
                # Deliberately next to the price-forecast entity above,
                # because the setup guide confused the two and promised
                # this override on that field. "Auto" keeps the historic
                # ladder (Solcast, then Forecast.Solar, then Open-Meteo, then
                # Helios); naming one wins only while it is actually installed.
                vol.Optional(
                    "solar_forecast_source",
                    default=current_config.get("solar_forecast_source", "auto"),
                ): selector.SelectSelector(
                    selector.SelectSelectorConfig(
                        options=["auto", "solcast", "forecast_solar", "open_meteo", "helios"],
                        translation_key="solar_forecast_source",
                        mode=selector.SelectSelectorMode.DROPDOWN,
                    )
                ),
                # #359 — dynamic-tariff price classification mode. The
                # legacy fixed thresholds (0.15 / 0.35 CHF) mis-bucketed
                # everything as "normal" on UK/AU/NL providers whose
                # daily range is 0.05–0.80 €/kWh. Percentile (default)
                # bucket relative to today's 24-hour price distribution.
                vol.Optional(
                    "tariff_classification_mode",
                    default=_c("tariff_classification_mode", "percentile"),
                ): selector.SelectSelector(
                    selector.SelectSelectorConfig(
                        options=["percentile", "static"],
                        translation_key="tariff_classification_mode",
                        mode=selector.SelectSelectorMode.DROPDOWN,
                    )
                ),
                # #417: max raised 1.0 -> 5.0 (and export 0.5 -> 5.0) for
                # high-unit currencies (SEK/NOK/CZK/PLN ~1-5 per kWh) --
                # same fix the cheap/expensive threshold number entities
                # got in v1.7.0-beta.21. The import rate doubles as the
                # dynamic-tariff fallback price, so capping it at 1.0
                # forced a wrong fallback on those markets.
                vol.Optional(
                    "electricity_import_rate",
                    default=_c("electricity_import_rate", DEFAULT_ELECTRICITY_IMPORT_RATE),
                ): selector.NumberSelector(
                    selector.NumberSelectorConfig(min=0.0, max=10000.0, step=0.001, unit_of_measurement=f"{currency}/kWh", mode=cast(Any, "box"))  # #549 currency-agnostic
                ),
                vol.Optional(
                    "electricity_off_peak_rate",
                    # (#1040) Unsaved, it is the import rate — one price, as
                    # the backend reads it. A saved 0 is a free night, not
                    # "unset": the old `or` showed 0.3387 and Submit saved it.
                    default=_c("electricity_off_peak_rate", _c(
                        "electricity_nt_rate",
                        _unsaved_off_peak_shown(current_config))),
                ): selector.NumberSelector(
                    selector.NumberSelectorConfig(min=0.0, max=10000.0, step=0.001, unit_of_measurement=f"{currency}/kWh", mode=cast(Any, "box"))  # #549 currency-agnostic
                ),
                vol.Optional(
                    "electricity_export_rate",
                    default=_c("electricity_export_rate", 0.075),
                ): selector.NumberSelector(
                    selector.NumberSelectorConfig(min=0.0, max=10000.0, step=0.001, unit_of_measurement=f"{currency}/kWh", mode=cast(Any, "box"))  # #549 currency-agnostic
                ),
                vol.Optional(
                    "demand_charge_rate",
                    default=_c("demand_charge_rate", 4.32),
                ): selector.NumberSelector(
                    selector.NumberSelectorConfig(min=0.0, max=100000.0, step=0.01, unit_of_measurement=f"{currency}/kW/Mt", mode=cast(Any, "box"))  # #549 currency-agnostic
                ),
                # Grid import surcharge is meaningful only for dynamic
                # tariffs. Static/calendar providers never consume it, so
                # hiding it there avoids a silent no-op configuration.
                **({
                    vol.Optional(
                        "grid_import_surcharge",
                        default=_c("grid_import_surcharge", 0.0),
                    ): selector.NumberSelector(
                        selector.NumberSelectorConfig(min=0.0, max=10000.0, step=0.001, unit_of_measurement=f"{currency}/kWh", mode=cast(Any, "box"))  # #549 currency-agnostic / SEK/NOK/HUF-safe
                    ),
                } if _c("tariff_mode", "static") == "dynamic" else {}),
                # (#1077) What a kWh is worth. A preset fills the fields;
                # "none" is every country without these charges, and with
                # it every price stays what it was.
                vol.Optional(
                    "tariff_value_preset",
                    default=_c("tariff_value_preset", VALUE_DEFAULTS["tariff_value_preset"]),
                ): selector.SelectSelector(
                    selector.SelectSelectorConfig(
                        options=list(PRESETS),
                        translation_key="tariff_value_preset",
                        mode=selector.SelectSelectorMode.DROPDOWN,
                    )
                ),
                # What the price sensor already holds — the rule that keeps
                # tax from being added twice (docs/TARIFF_MODELS.md).
                vol.Optional(
                    "import_price_basis",
                    default=_c("import_price_basis",
                               VALUE_DEFAULTS["import_price_basis"]),
                ): selector.SelectSelector(
                    selector.SelectSelectorConfig(
                        options=list(PRICE_BASES),
                        translation_key="import_price_basis",
                        mode=selector.SelectSelectorMode.DROPDOWN,
                    )
                ),
                vol.Optional(
                    "import_markup",
                    default=_c("import_markup", VALUE_DEFAULTS["import_markup"]),
                ): _value_number("import_markup", f"{currency}/kWh"),
                vol.Optional(
                    "import_energy_tax",
                    default=_c("import_energy_tax",
                               VALUE_DEFAULTS["import_energy_tax"]),
                ): _value_number("import_energy_tax", f"{currency}/kWh"),
                vol.Optional(
                    "import_vat_percent",
                    default=_c("import_vat_percent",
                               VALUE_DEFAULTS["import_vat_percent"]),
                ): _value_number("import_vat_percent", "%"),
                vol.Optional(
                    "feed_in_fee_model",
                    # (#1529) a saved choice that is no choice any more
                    # (the removed fixed monthly fee) shows as "None"
                    default=known_fee_model(_c(
                        "feed_in_fee_model",
                        VALUE_DEFAULTS["feed_in_fee_model"])),
                ): selector.SelectSelector(
                    selector.SelectSelectorConfig(
                        options=list(FEE_MODELS),
                        translation_key="feed_in_fee_model",
                        mode=selector.SelectSelectorMode.DROPDOWN,
                    )
                ),
                vol.Optional(
                    "feed_in_fee",
                    default=_c("feed_in_fee", VALUE_DEFAULTS["feed_in_fee"]),
                ): _value_number("feed_in_fee", f"{currency}/kWh"),
                vol.Optional(
                    "feed_in_fee_tiers",
                    description={"suggested_value": current_config.get(
                        "feed_in_fee_tiers") or None},
                ): selector.TextSelector(),
                # (#1090) Below this export value SEM stops exporting: the
                # battery and the loads take the sun first. 0 = only when
                # the value is negative, the rule SEM always had.
                vol.Optional(
                    "export_value_threshold",
                    default=_c("export_value_threshold",
                               DEFAULT_EXPORT_VALUE_THRESHOLD),
                ): _value_number("export_value_threshold", f"{currency}/kWh"),
                vol.Optional(
                    "update_interval",
                    default=_c("update_interval", DEFAULT_UPDATE_INTERVAL),
                ): selector.NumberSelector(
                    selector.NumberSelectorConfig(min=10, max=60, step=5, unit_of_measurement="s", mode=cast(Any, "slider"))
                ),
                # (#1213) the grid sensors are set at setup and changed in the
                # config card; Settings no longer asks for them a second time.
            }),
            errors=errors,
        )

    async def async_step_load_management(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle load management options."""
        errors: dict[str, str] = {}

        if user_input is not None:
            # (#717) The three levels are an ordered ladder, and getting the
            # order wrong is silently destructive rather than merely odd: an
            # emergency level at or below the target means ``LoadManager``
            # escalates to EMERGENCY shedding before the target it is meant
            # to defend is even reached. Raising the target and leaving the
            # other two at their old values is the easy way to land here, so
            # say so instead of saving it.
            #
            # (#716) An install with no grid ceiling has no ladder to order,
            # so skip the check rather than force three meaningless numbers
            # into line before the user can save the opt-out.
            _target = float(user_input.get("target_peak_limit", 0) or 0)
            _warn = float(user_input.get("warning_peak_level", 0) or 0)
            _emerg = float(user_input.get("emergency_peak_level", 0) or 0)
            if not user_input.get("peak_limit_unlimited", False):
                if _warn >= _target:
                    errors["warning_peak_level"] = "peak_warning_not_below_target"
                if _emerg <= _target:
                    errors["emergency_peak_level"] = "peak_emergency_not_above_target"

            if not errors:
                _merge_form_input(self, self._data, user_input)
                return await self.async_step_heat_pump()

        current_config = {**self.config_entry.data, **self.config_entry.options}
        _c: Callable[[str, Any], Any]
        _c = lambda key, fb: self._cfg(current_config, key, fb)

        data_defaults = {
            "load_management_enabled": _c("load_management_enabled", DEFAULT_LOAD_MANAGEMENT_ENABLED),
            "target_peak_limit": _c("target_peak_limit", DEFAULT_TARGET_PEAK_LIMIT),
            "warning_peak_level": _c("warning_peak_level", DEFAULT_WARNING_PEAK_LEVEL),
            "emergency_peak_level": _c("emergency_peak_level", DEFAULT_EMERGENCY_PEAK_LEVEL),
            "peak_limit_unlimited": _c("peak_limit_unlimited", DEFAULT_PEAK_LIMIT_UNLIMITED),
            # (#1021) the grid operator's relay and its limit
            "shed_signal_entity": _c("shed_signal_entity", None),
            "shed_signal_limit": _c("shed_signal_limit", DEFAULT_SHED_SIGNAL_LIMIT),
        }

        return self.async_show_form(
            step_id="load_management",
            data_schema=vol.Schema({
                vol.Required(
                    "load_management_enabled",
                    default=data_defaults["load_management_enabled"],
                ): selector.BooleanSelector(),
                # (#716) The opt-out for installs whose grid connection is
                # large enough that no household load can threaten it. Its own
                # boolean, NOT ``load_management_enabled = False``: that switch
                # only stops SEM *shedding*, while the ceiling still constrains
                # everything SEM *sizes* (the EV night rate above all). Turning
                # off shedding and silently going unlimited would hand an EV
                # the whole house.
                vol.Required(
                    "peak_limit_unlimited",
                    default=data_defaults["peak_limit_unlimited"],
                ): selector.BooleanSelector(),
                # (#717) All three share one range and a box input — see the
                # install step for why a slider is wrong here. They used to
                # cap at 15/15/20 kW, which no North-American service fits.
                vol.Required(
                    "target_peak_limit",
                    default=data_defaults["target_peak_limit"],
                ): selector.NumberSelector(
                    selector.NumberSelectorConfig(
                        min=MIN_PEAK_LIMIT_KW, max=MAX_PEAK_LIMIT_KW,
                        step=PEAK_LIMIT_STEP_KW,
                        unit_of_measurement="kW", mode=cast(Any, "box")
                    )
                ),
                vol.Required(
                    "warning_peak_level",
                    default=data_defaults["warning_peak_level"],
                ): selector.NumberSelector(
                    selector.NumberSelectorConfig(
                        min=MIN_PEAK_LIMIT_KW, max=MAX_PEAK_LIMIT_KW,
                        step=PEAK_LIMIT_STEP_KW,
                        unit_of_measurement="kW", mode=cast(Any, "box")
                    )
                ),
                vol.Required(
                    "emergency_peak_level",
                    default=data_defaults["emergency_peak_level"],
                ): selector.NumberSelector(
                    selector.NumberSelectorConfig(
                        min=MIN_PEAK_LIMIT_KW, max=MAX_PEAK_LIMIT_KW,
                        step=PEAK_LIMIT_STEP_KW,
                        unit_of_measurement="kW", mode=cast(Any, "box")
                    )
                ),
                # (#1021) The grid operator's reduce-load relay (§14a EnWG,
                # ripple control). Optional: empty = the feature is inert.
                vol.Optional(
                    "shed_signal_entity",
                    description={"suggested_value": data_defaults["shed_signal_entity"]},
                ): selector.EntitySelector(
                    selector.EntitySelectorConfig(
                        domain=["binary_sensor", "input_boolean"])
                ),
                vol.Required(
                    "shed_signal_limit",
                    default=data_defaults["shed_signal_limit"],
                ): selector.NumberSelector(
                    selector.NumberSelectorConfig(
                        min=MIN_PEAK_LIMIT_KW, max=MAX_PEAK_LIMIT_KW,
                        step=PEAK_LIMIT_STEP_KW,
                        unit_of_measurement="kW", mode=cast(Any, "box")
                    )
                ),
            }),
            errors=errors
        )

    def _heat_pump_tariff_fields(self, current: Callable[[str], Any]) -> dict[str, Any]:
        """(#812) The pump's own tariff: a fixed rate or a price entity, and
        its own meter. All empty = the house tariff. ``current(key)`` reads the
        saved value (the primary pump's flat key, or one row of ``heat_pumps``).
        """
        hass = getattr(self, "hass", None)
        currency = getattr(getattr(hass, "config", None), "currency", None) or "EUR"
        return {
            vol.Optional(
                "heat_pump_tariff_rate",
                description={"suggested_value": current("heat_pump_tariff_rate")},
            ): _value_number("heat_pump_tariff_rate", f"{currency}/kWh"),
            vol.Optional(
                "heat_pump_tariff_entity",
                description={"suggested_value": current("heat_pump_tariff_entity")},
            ): selector.EntitySelector(
                selector.EntitySelectorConfig(domain=["sensor", "input_number"])),
            vol.Optional(
                "heat_pump_tariff_meter",
                description={"suggested_value": current("heat_pump_tariff_meter")},
            ): selector.EntitySelector(
                selector.EntitySelectorConfig(domain="sensor", device_class="energy")),
        }

    async def async_step_heat_pump(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle heat pump SG-Ready configuration.

        Two control paths are supported (#437):

        - **SG-Ready** — configure both relay entities. Drives the heat
          pump via the standard SG-Ready relay table: NORMAL / BOOST /
          FORCE_ON. State 1 (BLOCKED) is the grid operator's own
          ripple-control lock — SEM does not drive it and has no
          Sperrzeiten surface (#664). For Viessmann / Stiebel Eltron /
          Vaillant and similar hardware-relay setups.
        - **Climate-only** — configure only ``heat_pump_climate_entity``.
          Drives ``climate.set_temperature`` with ``boost_offset``
          increments when surplus is available. For Nibe, Mitsubishi,
          Daikin and any integration that exposes a climate entity but
          no SG-Ready binary inputs.

        Both paths can also coexist (SG-Ready relays + climate boost
        for additional thermal storage).

        Configuring no relays AND no climate entity = the heat pump
        step is intentionally skipped (existing behaviour, leaves the
        controller unregistered).
        """
        errors: dict[str, str] = {}
        note = await _option_note(getattr(self, "hass", None))

        if user_input is not None:
            # #437: validate the two-path rule — if the user fills ONE
            # of the relay entities but not BOTH, AND has no climate
            # entity, the controller can't be driven. Reject so the
            # user doesn't ship a half-configured heat pump that
            # silently does nothing.
            relay1 = user_input.get("heat_pump_relay1_entity")
            relay2 = user_input.get("heat_pump_relay2_entity")
            climate = user_input.get("heat_pump_climate_entity")
            has_one_relay = bool(relay1) ^ bool(relay2)
            has_climate = bool(climate)
            service = (user_input.get("heat_pump_sg_ready_service") or "").strip()
            svc_data_raw = (user_input.get("heat_pump_sg_ready_service_data") or "").strip()
            if _heat_pump_hits_security(getattr(self, "hass", None), user_input):
                errors["base"] = "heat_pump_security_device"
            elif has_one_relay and not has_climate and not service:
                errors["base"] = "heat_pump_partial_relays"
            elif _contact_values_missing(user_input.get):
                errors["base"] = "heat_pump_contact_values_missing"
            elif service and "." not in service:
                errors["base"] = "heat_pump_service_invalid"
            elif svc_data_raw and _parse_service_data(svc_data_raw) is None:
                errors["base"] = "heat_pump_service_data_invalid"
            else:
                _merge_form_input(self, self._data, user_input)
                return await self.async_step_heat_pump_menu()

        current_config = {**self.config_entry.data, **self.config_entry.options}
        _c: Callable[[str, Any], Any]
        _c = lambda key, fb: self._cfg(current_config, key, fb)

        def _opt(key: str) -> Any | None:
            v = current_config.get(key)
            return v if v is not None else None

        return self.async_show_form(
            step_id="heat_pump",
            data_schema=vol.Schema({
                vol.Optional(
                    "heat_pump_relay1_entity",
                    description={"suggested_value": _opt("heat_pump_relay1_entity")},
                ): selector.EntitySelector(
                    selector.EntitySelectorConfig(domain=SG_READY_CONTACT_DOMAINS)
                ),
                vol.Optional(
                    "heat_pump_relay2_entity",
                    description={"suggested_value": _opt("heat_pump_relay2_entity")},
                ): selector.EntitySelector(
                    selector.EntitySelectorConfig(domain=SG_READY_CONTACT_DOMAINS)
                ),
                vol.Optional(
                    "heat_pump_invert_sg_ready",
                    default=_c("heat_pump_invert_sg_ready", False),
                ): selector.BooleanSelector(),
                # (#1323) step down in a shortfall: off unless picked
                vol.Optional(
                    "heat_pump_step_down",
                    default=_c("heat_pump_step_down", "off") or "off",
                ): selector.SelectSelector(
                    selector.SelectSelectorConfig(
                        options=["off", "setpoint", "block"],
                        translation_key="heat_pump_step_down",
                        mode=selector.SelectSelectorMode.DROPDOWN,
                    )
                ),
                # (#801) A contact may be a text/number/select entity instead
                # of a switch (EMS-ESP carries SG-Ready as bit-string text
                # fields). These say what to WRITE for that contact's two
                # states; leave empty for a switch contact.
                vol.Optional(
                    "heat_pump_relay1_on_value",
                    description={"suggested_value": _option_text(_opt("heat_pump_relay1_on_value"))},
                ): _option_field(getattr(self, "hass", None), _opt("heat_pump_relay1_entity"), _opt("heat_pump_relay1_on_value"), note),
                vol.Optional(
                    "heat_pump_relay1_off_value",
                    description={"suggested_value": _option_text(_opt("heat_pump_relay1_off_value"))},
                ): _option_field(getattr(self, "hass", None), _opt("heat_pump_relay1_entity"), _opt("heat_pump_relay1_off_value"), note),
                vol.Optional(
                    "heat_pump_relay2_on_value",
                    description={"suggested_value": _option_text(_opt("heat_pump_relay2_on_value"))},
                ): _option_field(getattr(self, "hass", None), _opt("heat_pump_relay2_entity"), _opt("heat_pump_relay2_on_value"), note),
                vol.Optional(
                    "heat_pump_relay2_off_value",
                    description={"suggested_value": _option_text(_opt("heat_pump_relay2_off_value"))},
                ): _option_field(getattr(self, "hass", None), _opt("heat_pump_relay2_entity"), _opt("heat_pump_relay2_off_value"), note),
                vol.Optional(
                    "heat_pump_climate_entity",
                    description={"suggested_value": _opt("heat_pump_climate_entity")},
                ): selector.EntitySelector(
                    selector.EntitySelectorConfig(domain="climate")
                ),
                vol.Optional(
                    "heat_pump_power_sensor",
                    description={"suggested_value": _opt("heat_pump_power_sensor")},
                ): _power_sensor_selector(getattr(self, "hass", None)),
                # (#1081) the heat meter: SEM learns the pump's COP from it
                vol.Optional(
                    "heat_pump_heat_energy_sensor",
                    description={"suggested_value": _opt("heat_pump_heat_energy_sensor")},
                ): selector.EntitySelector(
                    selector.EntitySelectorConfig(domain="sensor", device_class="energy")
                ),
                vol.Optional(
                    "heat_pump_boost_offset",
                    default=_c("heat_pump_boost_offset", 2.0),
                ): selector.NumberSelector(
                    selector.NumberSelectorConfig(
                        min=0, max=10.0, step=0.5, unit_of_measurement="°C", mode=cast(Any, "slider")
                    )
                ),
                vol.Optional(
                    "heat_pump_max_setpoint",
                    default=_c("heat_pump_max_setpoint", 55.0),
                ): selector.NumberSelector(
                    selector.NumberSelectorConfig(
                        min=30.0, max=80.0, step=1.0, unit_of_measurement="°C", mode=cast(Any, "slider")
                    )
                ),
                vol.Optional(
                    "heat_pump_priority",
                    default=_c("heat_pump_priority", 4),
                ): selector.NumberSelector(
                    selector.NumberSelectorConfig(
                        min=1, max=10, step=1, mode=cast(Any, "slider")
                    )
                ),
                # (#801) SG-Ready as a SERVICE CALL — for heat pumps whose
                # control surface is a command (Buderus via EMS-ESP), not a
                # relay pair. domain.service; data is JSON and may use
                # {state}/{relay1}/{relay2} placeholders.
                vol.Optional(
                    "heat_pump_sg_ready_service",
                    description={"suggested_value": _opt("heat_pump_sg_ready_service")},
                ): selector.TextSelector(),
                vol.Optional(
                    "heat_pump_sg_ready_service_data",
                    description={"suggested_value": _opt("heat_pump_sg_ready_service_data")},
                ): selector.TextSelector(),
                vol.Optional(
                    "heat_pump_sg_ready_state_entity",
                    description={"suggested_value": _opt("heat_pump_sg_ready_state_entity")},
                ): selector.EntitySelector(
                    selector.EntitySelectorConfig(domain=["sensor", "select", "input_select"])
                ),
                **OptionsFlowHandler._heat_pump_tariff_fields(self, _opt),
            }),
            errors=errors,
        )

    # ── #685: additional heat pumps ─────────────────────────────────
    # The flat heat_pump_* keys stay the PRIMARY unit (every existing
    # reader — diagnose, card, registration — keeps working untouched).
    # Additional units live in the ``heat_pumps`` list, one dict per
    # unit with the same key names. Mirrors the ev_chargers menu (#112).

    async def async_step_heat_pump_menu(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Multi-heat-pump menu: add another unit or continue (#685)."""
        if user_input is not None:
            action = user_input.get("action", "continue")
            if action == "add_heat_pump":
                self._edit_hp_index = None
                return await self.async_step_heat_pump_unit()
            if action.startswith("edit_heat_pump:"):
                self._edit_hp_index = int(action.split(":", 1)[1])
                return await self.async_step_heat_pump_unit()
            if action.startswith("remove_heat_pump:"):
                idx = int(action.split(":", 1)[1])
                pumps = _draft_list(self, "heat_pumps")
                if 0 <= idx < len(pumps):
                    removed = pumps.pop(idx)
                    self._data["heat_pumps"] = pumps
                    _LOGGER.info("Removed heat pump '%s' (%d additional left)",
                                 removed.get("name", idx), len(pumps))
                return await self.async_step_heat_pump_menu()
            return await self.async_step_battery_scheduler()

        pumps = _draft_list(self, "heat_pumps")
        options = [{"value": "continue",
                    "label": _flow_text(self, "flow_continue_heat_pumps",
                                        "Continue ({count} heat pumps set up)",
                                        count=1 + len(pumps))}]
        for i, hp in enumerate(pumps):
            options.append({"value": f"edit_heat_pump:{i}",
                            "label": _flow_text(self, "flow_edit_item", "Edit: {name}", name=device_display_name(getattr(self, 'hass', None), hp.get('name'), 'heat_pump', number=i + 2))})
            options.append({"value": f"remove_heat_pump:{i}",
                            "label": _flow_text(self, "flow_remove_item", "Remove: {name}", name=device_display_name(getattr(self, 'hass', None), hp.get('name'), 'heat_pump', number=i + 2))})
        options.append({"value": "add_heat_pump",
                        "label": _flow_text(self, "flow_add_heat_pump", "Add another heat pump")})
        return self.async_show_form(
            step_id="heat_pump_menu",
            data_schema=vol.Schema({
                vol.Required("action", default="continue"): selector.SelectSelector(
                    selector.SelectSelectorConfig(
                        options=cast(Any, options), mode=selector.SelectSelectorMode.LIST)
                ),
            }),
        )

    async def async_step_heat_pump_unit(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Add or edit one ADDITIONAL heat pump (#685)."""
        errors: dict[str, str] = {}
        note = await _option_note(getattr(self, "hass", None))
        pumps = _draft_list(self, "heat_pumps")
        editing = getattr(self, "_edit_hp_index", None)
        row = pumps[editing] if editing is not None and editing < len(pumps) else {}

        if user_input is not None:
            relay1 = user_input.get("heat_pump_relay1_entity")
            relay2 = user_input.get("heat_pump_relay2_entity")
            climate = user_input.get("heat_pump_climate_entity")
            service = (user_input.get("heat_pump_sg_ready_service") or "").strip()
            svc_data_raw = (user_input.get("heat_pump_sg_ready_service_data") or "").strip()
            if _heat_pump_hits_security(getattr(self, "hass", None), user_input):
                errors["base"] = "heat_pump_security_device"
            elif not ((relay1 and relay2) or climate or service):
                errors["base"] = "heat_pump_no_control"
            elif bool(relay1) ^ bool(relay2) and not (climate or service):
                errors["base"] = "heat_pump_partial_relays"
            elif _contact_values_missing(user_input.get):
                errors["base"] = "heat_pump_contact_values_missing"
            elif service and "." not in service:
                errors["base"] = "heat_pump_service_invalid"
            elif svc_data_raw and _parse_service_data(svc_data_raw) is None:
                errors["base"] = "heat_pump_service_data_invalid"
            else:
                new_row = {k: v for k, v in user_input.items() if v not in (None, "")}
                if editing is not None and editing < len(pumps):
                    new_row.setdefault("id", pumps[editing].get("id", f"heat_pump_{editing + 2}"))
                    pumps[editing] = new_row
                else:
                    # (#990) The id must not be derived from the POSITION:
                    # that is unique only while the list is append-only, and
                    # removal — the gesture this step now has to survive —
                    # ends that. Remove "Heat Pump 2" from [2, 3] and the
                    # next Add mints heat_pump_3 a second time, which
                    # ``register_device`` resolves by keeping one of the two.
                    # (#1421) Nor a number a heat pump ever had: SEM's store
                    # keeps its day runtime and meter reading under the id.
                    _hp_id = _new_unit_id(self, HEAT_PUMPS, pumps)
                    new_row.setdefault("id", _hp_id)
                    new_row.setdefault(
                        "name", f"{HEAT_PUMP_DEFAULT} {_hp_id.rsplit('_', 1)[-1]}")
                    pumps.append(new_row)
                self._data["heat_pumps"] = pumps
                self._edit_hp_index = None
                return await self.async_step_heat_pump_menu()

        def _row(key: str, fb: bool | str | float | None = None) -> Any:
            v = row.get(key)
            return v if v not in (None, "") else fb

        return self.async_show_form(
            step_id="heat_pump_unit",
            data_schema=vol.Schema({
                vol.Optional(
                    "name",
                    description={"suggested_value": _row("name")},
                ): selector.TextSelector(),
                vol.Optional(
                    "heat_pump_relay1_entity",
                    description={"suggested_value": _row("heat_pump_relay1_entity")},
                ): selector.EntitySelector(
                    selector.EntitySelectorConfig(domain=SG_READY_CONTACT_DOMAINS)
                ),
                vol.Optional(
                    "heat_pump_relay2_entity",
                    description={"suggested_value": _row("heat_pump_relay2_entity")},
                ): selector.EntitySelector(
                    selector.EntitySelectorConfig(domain=SG_READY_CONTACT_DOMAINS)
                ),
                vol.Optional(
                    "heat_pump_invert_sg_ready",
                    default=bool(_row("heat_pump_invert_sg_ready", False)),
                ): selector.BooleanSelector(),
                # (#1323) step down in a shortfall: off unless picked
                vol.Optional(
                    "heat_pump_step_down",
                    default=_row("heat_pump_step_down", "off") or "off",
                ): selector.SelectSelector(
                    selector.SelectSelectorConfig(
                        options=["off", "setpoint", "block"],
                        translation_key="heat_pump_step_down",
                        mode=selector.SelectSelectorMode.DROPDOWN,
                    )
                ),
                # (#801) see the primary heat-pump step.
                vol.Optional(
                    "heat_pump_relay1_on_value",
                    description={"suggested_value": _option_text(_row("heat_pump_relay1_on_value"))},
                ): _option_field(getattr(self, "hass", None), _row("heat_pump_relay1_entity"), _row("heat_pump_relay1_on_value"), note),
                vol.Optional(
                    "heat_pump_relay1_off_value",
                    description={"suggested_value": _option_text(_row("heat_pump_relay1_off_value"))},
                ): _option_field(getattr(self, "hass", None), _row("heat_pump_relay1_entity"), _row("heat_pump_relay1_off_value"), note),
                vol.Optional(
                    "heat_pump_relay2_on_value",
                    description={"suggested_value": _option_text(_row("heat_pump_relay2_on_value"))},
                ): _option_field(getattr(self, "hass", None), _row("heat_pump_relay2_entity"), _row("heat_pump_relay2_on_value"), note),
                vol.Optional(
                    "heat_pump_relay2_off_value",
                    description={"suggested_value": _option_text(_row("heat_pump_relay2_off_value"))},
                ): _option_field(getattr(self, "hass", None), _row("heat_pump_relay2_entity"), _row("heat_pump_relay2_off_value"), note),
                vol.Optional(
                    "heat_pump_climate_entity",
                    description={"suggested_value": _row("heat_pump_climate_entity")},
                ): selector.EntitySelector(
                    selector.EntitySelectorConfig(domain="climate")
                ),
                vol.Optional(
                    "heat_pump_power_sensor",
                    description={"suggested_value": _row("heat_pump_power_sensor")},
                ): _power_sensor_selector(getattr(self, "hass", None)),
                vol.Optional(
                    "heat_pump_energy_sensor",
                    description={"suggested_value": _row("heat_pump_energy_sensor")},
                ): selector.EntitySelector(
                    selector.EntitySelectorConfig(domain="sensor", device_class="energy")
                ),
                vol.Optional(
                    "heat_pump_heat_energy_sensor",
                    description={"suggested_value": _row("heat_pump_heat_energy_sensor")},
                ): selector.EntitySelector(
                    selector.EntitySelectorConfig(domain="sensor", device_class="energy")
                ),
                vol.Optional(
                    "heat_pump_temperature_sensor",
                    description={"suggested_value": _row("heat_pump_temperature_sensor")},
                ): selector.EntitySelector(
                    selector.EntitySelectorConfig(domain="sensor", device_class="temperature")
                ),
                vol.Optional(
                    "heat_pump_rated_power",
                    default=float(_row("heat_pump_rated_power", 2000.0)),
                ): bounds_selector("heat_pump_rated_power"),
                vol.Optional(
                    "heat_pump_boost_offset",
                    default=float(_row("heat_pump_boost_offset", 2.0)),
                ): selector.NumberSelector(
                    selector.NumberSelectorConfig(
                        min=0, max=10.0, step=0.5, unit_of_measurement="°C", mode=cast(Any, "slider"))
                ),
                vol.Optional(
                    "heat_pump_max_setpoint",
                    default=float(_row("heat_pump_max_setpoint", 55.0)),
                ): selector.NumberSelector(
                    selector.NumberSelectorConfig(
                        min=30.0, max=80.0, step=1.0, unit_of_measurement="°C", mode=cast(Any, "slider"))
                ),
                vol.Optional(
                    "heat_pump_force_on_threshold",
                    default=float(_row("heat_pump_force_on_threshold", 5000.0)),
                ): bounds_selector("heat_pump_force_on_threshold"),
                vol.Optional(
                    "heat_pump_priority",
                    default=int(_row("heat_pump_priority", 4)),
                ): selector.NumberSelector(
                    selector.NumberSelectorConfig(min=1, max=10, step=1, mode=cast(Any, "slider"))
                ),
                vol.Optional(
                    "heat_pump_sg_ready_service",
                    description={"suggested_value": _row("heat_pump_sg_ready_service")},
                ): selector.TextSelector(),
                vol.Optional(
                    "heat_pump_sg_ready_service_data",
                    description={"suggested_value": _row("heat_pump_sg_ready_service_data")},
                ): selector.TextSelector(),
                vol.Optional(
                    "heat_pump_sg_ready_state_entity",
                    description={"suggested_value": _row("heat_pump_sg_ready_state_entity")},
                ): selector.EntitySelector(
                    selector.EntitySelectorConfig(domain=["sensor", "select", "input_select"])
                ),
                **OptionsFlowHandler._heat_pump_tariff_fields(self, _row),
            }),
            errors=errors,
        )

    async def async_step_battery_scheduler(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle battery charge scheduler options (#6)."""
        errors: dict[str, str] = {}

        if user_input is not None:
            _merge_form_input(self, self._data, user_input)
            if self._data.get("battery_charge_platform") == "deye":
                return await self.async_step_deye()
            return await self.async_step_pv_naming()

        current_config = {**self.config_entry.data, **self.config_entry.options}
        _c: Callable[[str, Any], Any]
        _c = lambda key, fb: self._cfg(current_config, key, fb)

        return self.async_show_form(
            step_id="battery_scheduler",
            data_schema=vol.Schema({
                # (#900) Every platform the adapter factory knows, and the
                # stored value as the default — ``auto`` when there is none.
                # This page used to offer generic / deye only and DEFAULT to
                # generic: one walk through it demoted a Huawei install to
                # the generic adapter (no forcible charge, no #538
                # idempotency) without the user choosing anything.
                vol.Optional(
                    "battery_charge_platform",
                    default=_c("battery_charge_platform", "auto"),
                ): selector.SelectSelector(
                    selector.SelectSelectorConfig(
                        options=["auto", "huawei", "goodwe", "deye", "generic"],
                        translation_key="battery_charge_platform",
                        mode=selector.SelectSelectorMode.DROPDOWN,
                    )
                ),
                vol.Optional(
                    "battery_charge_scheduler_enabled",
                    default=_c("battery_charge_scheduler_enabled", False),
                ): selector.BooleanSelector(),
                vol.Optional(
                    "battery_max_charge_power_w",
                    default=_c("battery_max_charge_power_w", 5000),
                ): selector.NumberSelector(
                    selector.NumberSelectorConfig(
                        min=500, max=25000, step=100,
                        unit_of_measurement="W",
                        mode=selector.NumberSelectorMode.BOX,
                    )
                ),
                # (#820, 2.1 audit) The inverter's AC output limit: the
                # what-if simulation cuts the sun of a larger array at it
                # (``analytics/simulation/battery_sim.py``). 0 = not set.
                vol.Optional(
                    "inverter_ac_limit_w",
                    default=_c("inverter_ac_limit_w", 0),
                ): bounds_selector("inverter_ac_limit_w", mode="box"),
                vol.Optional(
                    "battery_roundtrip_efficiency",
                    default=_c("battery_roundtrip_efficiency", 0.92),
                ): selector.NumberSelector(
                    selector.NumberSelectorConfig(
                        min=0.70, max=0.99, step=0.01,
                        mode=selector.NumberSelectorMode.SLIDER,
                    )
                ),
                vol.Optional(
                    "battery_cycle_cost",
                    default=_c("battery_cycle_cost", 0.02),
                ): selector.NumberSelector(
                    selector.NumberSelectorConfig(
                        min=0, max=0.50, step=0.001,
                        unit_of_measurement="EUR/kWh",
                        mode=selector.NumberSelectorMode.BOX,
                    )
                ),
                vol.Optional(
                    "battery_precharge_trigger_hour",
                    default=_c("battery_precharge_trigger_hour", 21),
                ): selector.NumberSelector(
                    selector.NumberSelectorConfig(
                        min=18, max=23, step=1,
                        mode=selector.NumberSelectorMode.SLIDER,
                    )
                ),
                vol.Optional(
                    "battery_replan_interval_min",
                    default=_c("battery_replan_interval_min", 30),
                ): selector.NumberSelector(
                    selector.NumberSelectorConfig(
                        min=5, max=120, step=5,
                        unit_of_measurement="min",
                        mode=selector.NumberSelectorMode.SLIDER,
                    )
                ),
                vol.Optional(
                    "battery_prefer_consecutive_window",
                    default=_c("battery_prefer_consecutive_window", True),
                ): selector.BooleanSelector(),
                vol.Optional(
                    "battery_max_target_soc",
                    default=_c("battery_max_target_soc", 95.0),
                ): selector.NumberSelector(
                    selector.NumberSelectorConfig(
                        min=50, max=100, step=5,
                        unit_of_measurement="%",
                        mode=selector.NumberSelectorMode.SLIDER,
                    )
                ),
                vol.Optional(
                    "battery_min_deficit_kwh",
                    default=_c("battery_min_deficit_kwh", 2.0),
                ): selector.NumberSelector(
                    selector.NumberSelectorConfig(
                        min=0.5, max=10, step=0.5,
                        unit_of_measurement="kWh",
                        mode=selector.NumberSelectorMode.BOX,
                    )
                ),
                vol.Optional(
                    "battery_pessimism_weight",
                    default=_c("battery_pessimism_weight", 0.3),
                ): selector.NumberSelector(
                    selector.NumberSelectorConfig(
                        min=0.0, max=1.0, step=0.1,
                        mode=selector.NumberSelectorMode.SLIDER,
                    )
                ),
                vol.Optional(
                    "battery_force_charge_negative_price",
                    default=_c("battery_force_charge_negative_price", True),
                ): selector.BooleanSelector(),
            }),
            errors=errors,
        )

    async def async_step_deye(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """(#709) Deye forced-grid-charge configuration section.

        Lets an operator wire a Deye hybrid inverter without editing YAML:
        the grid-charge switch, the charge-current number (unit A), the
        battery-voltage sensor, exactly six program groups (time/soc/charge
        entities), a safe max current, an optional BMS max current, an
        optional Work Mode select with two distinct mapping values, and the
        two safety gates (observer mode default **on**, actuation default
        **off** — so a bare config never writes until explicitly enabled).

        The submitted form is normalised into the documented Deye contract
        keys read by ``DeyeBatteryAdapter`` (``deye_program_groups`` as a
        list of six {time, soc, charge} dicts). Booleans stay real bools.
        The runtime snapshot store is never part of entry options — it is
        attached to the adapter at runtime, not serialised here.
        """
        errors: dict[str, str] = {}
        note = await _option_note(getattr(self, "hass", None))

        if user_input is not None:
            # Keep only the Deye-owned keys so a generic/other platform
            # doesn't accumulate stale deye_* keys.
            clean = {k: v for k, v in user_input.items() if k.startswith("deye_")}
            self._data["battery_charge_platform"] = user_input.get(
                "battery_charge_platform",
                self._data.get("battery_charge_platform", "auto"),
            )
            if self._data["battery_charge_platform"] == "deye":
                # Normalise the six numbered program groups into the list shape.
                groups = []
                for n in range(1, 7):
                    group = {
                        "time": clean.get(f"deye_program_{n}_time", "").strip(),
                        "soc": clean.get(f"deye_program_{n}_soc", "").strip(),
                        "charge": clean.get(f"deye_program_{n}_charge", "").strip(),
                    }
                    groups.append(group)
                self._data["deye_program_groups"] = groups

                # Validation: exactly six complete groups.
                if len(groups) != 6 or not all(
                    g["time"] and g["soc"] and g["charge"] for g in groups
                ):
                    errors["base"] = "deye_program_groups_incomplete"

                # Work Mode mappings must be explicit and distinct when enabled.
                load_first = clean.get("deye_work_mode_load_first_option", "").strip()
                battery_first = clean.get(
                    "deye_work_mode_battery_first_option", ""
                ).strip()
                if clean.get("deye_system_work_mode_control") is True:
                    labels = [
                        clean.get("deye_system_work_mode_selling_option", "").strip(),
                        clean.get("deye_system_work_mode_zero_load_option", "").strip(),
                        clean.get("deye_system_work_mode_zero_ct_option", "").strip(),
                    ]
                    if any(not v for v in labels) or len(set(labels)) != 3:
                        errors["deye_system_work_mode_selling_option"] = (
                            "deye_system_work_mode_mapping_not_distinct")
                if clean.get("deye_work_mode_control") is True:
                    if not load_first or not battery_first or load_first == battery_first:
                        errors["deye_work_mode_battery_first_option"] = (
                            "deye_work_mode_mapping_not_distinct"
                        )
                    force_mode = clean.get("deye_force_charge_work_mode", "")
                    if force_mode not in ("load_first", "battery_first"):
                        errors["deye_force_charge_work_mode"] = (
                            "deye_force_charge_work_mode_invalid"
                        )

                # Safety booleans must stay real bools (never strings).
                self._data["deye_observer_mode"] = clean.get(
                    "deye_observer_mode", True,
                ) is True
                self._data["deye_actuation_enabled"] = clean.get(
                    "deye_actuation_enabled", False,
                ) is True
                self._data["deye_program_control"] = clean.get(
                    "deye_program_control", True,
                ) is True
                self._data["deye_work_mode_control"] = clean.get(
                    "deye_work_mode_control", False,
                ) is True
                self._data["deye_system_work_mode_control"] = clean.get(
                    "deye_system_work_mode_control", False,
                ) is True
                # Copy the scalar Deye config terms through.
                for key in (
                    "deye_grid_charge_switch",
                    "deye_charge_current_entity",
                    "deye_battery_voltage_entity",
                    "deye_battery_voltage_max_age_s",
                    "deye_max_charge_current_a",
                    "deye_bms_max_charge_current_a",
                    "deye_max_discharge_power",
                    "deye_work_mode_entity",
                    "deye_work_mode_load_first_option",
                    "deye_work_mode_battery_first_option",
                    "deye_force_charge_work_mode",
                    "deye_system_work_mode_entity",
                    "deye_system_work_mode_selling_option",
                    "deye_system_work_mode_zero_load_option",
                    "deye_system_work_mode_zero_ct_option",
                ):
                    if clean.get(key) is not None:
                        self._data[key] = clean[key]
            else:
                # Non-Deye platform: drop stale Deye keys from the payload.
                for key in list(self._data.keys()):
                    if key.startswith("deye_") or key == "deye_program_groups":
                        self._data.pop(key, None)

            if not errors:
                return await self.async_step_pv_naming()

        current_config = {**self.config_entry.data, **self.config_entry.options}
        _c: Callable[[str, Any], Any]
        _c = lambda key, fb: self._cfg(current_config, key, fb)
        _platform = _c("battery_charge_platform", "generic")

        # Re-populate the six program slots from what was actually persisted.
        # Save normalises the numbered form fields into the ``deye_program_groups``
        # list (above), and the flat ``deye_program_<n>_<kind>`` keys are never
        # stored — so on reopen the fields must read the list shape (with the
        # numbered keys as fallback), mirroring the adapter's own slot
        # resolution order. Reading only the flat keys left every slot blank.
        _groups = current_config.get("deye_program_groups")

        def _prog(n: int, kind: str) -> Any:
            if isinstance(_groups, list) and len(_groups) >= n:
                group = _groups[n - 1]
                if isinstance(group, dict):
                    value = group.get(kind)
                    if value:
                        return value
            return _c(f"deye_program_{n}_{kind}", None)

        # (#1572) each mode name is picked from its select's own options
        _work_entity = _c("deye_work_mode_entity", None)
        _system_entity = (
            _c("deye_system_work_mode_entity", None)
            or _suggest_select_with_options(self.hass, (
                _c("deye_system_work_mode_selling_option", "Selling First"),
                _c("deye_system_work_mode_zero_load_option", "Zero Export To Load"),
                _c("deye_system_work_mode_zero_ct_option", "Zero Export To CT"),
            )))

        def _listed(entity: Any, described: dict[str, Any]) -> Any:
            return _option_field(
                getattr(self, "hass", None), entity, described["suggested_value"], note)

        return self.async_show_form(
            step_id="deye",
            data_schema=vol.Schema(
                {
                    vol.Optional(
                        "deye_grid_charge_switch",
                        description={"suggested_value": _c("deye_grid_charge_switch", None)},
                    ): selector.EntitySelector(
                        selector.EntitySelectorConfig(domain="switch")
                    ),
                    vol.Optional(
                        "deye_charge_current_entity",
                        description={"suggested_value": _c("deye_charge_current_entity", None)},
                    ): selector.EntitySelector(
                        selector.EntitySelectorConfig(domain=["number", "input_number"])
                    ),
                    vol.Optional(
                        "deye_battery_voltage_entity",
                        description={"suggested_value": _c("deye_battery_voltage_entity", None)},
                    ): selector.EntitySelector(
                        selector.EntitySelectorConfig(domain="sensor")
                    ),
                    vol.Optional(
                        "deye_battery_voltage_max_age_s",
                        default=_c("deye_battery_voltage_max_age_s", 30),
                    ): selector.NumberSelector(
                        selector.NumberSelectorConfig(
                            min=1, max=600, step=1,
                            unit_of_measurement="s",
                            mode=selector.NumberSelectorMode.BOX,
                        )
                    ),
                    # (#826) Ceiling raised 100 -> 200 to match the BMS
                    # field below. These two are a pair — the effective
                    # write is min(entity max, this, BMS) in deye.py —
                    # so SEM's own ceiling can never sensibly be the
                    # LOWER of the two: @ab-elco-clal could tell SEM his
                    # BMS allows 150 A and then not be allowed to let SEM
                    # write it ("Value 150.0 is too large"). Same class as
                    # #717, #746 and #813 — a field narrower than the
                    # thing it describes. The adapter still clamps to the
                    # real minimum of the three, so a raised ceiling grants
                    # nothing the hardware has not already agreed to.
                    vol.Optional(
                        "deye_max_charge_current_a",
                        default=_c("deye_max_charge_current_a", 25),
                    ): bounds_selector("deye_max_charge_current_a", mode="box"),
                    vol.Optional(
                        "deye_bms_max_charge_current_a",
                        default=_c("deye_bms_max_charge_current_a", 0),
                    ): bounds_selector("deye_bms_max_charge_current_a", mode="box"),
                    vol.Optional(
                        "deye_max_discharge_power",
                        default=_c("deye_max_discharge_power", 0),
                    ): selector.NumberSelector(
                        selector.NumberSelectorConfig(
                            min=0, max=50000, step=100,
                            unit_of_measurement="W",
                            mode=selector.NumberSelectorMode.BOX,
                        )
                    ),
                    vol.Optional(
                        "deye_program_control",
                        default=_c("deye_program_control", True),
                    ): selector.BooleanSelector(),
                    vol.Optional(
                        "deye_observer_mode",
                        default=_c("deye_observer_mode", True),
                    ): selector.BooleanSelector(),
                    vol.Optional(
                        "deye_actuation_enabled",
                        default=_c("deye_actuation_enabled", False),
                    ): selector.BooleanSelector(),
                    vol.Optional(
                        "deye_work_mode_control",
                        default=_c("deye_work_mode_control", False),
                    ): selector.BooleanSelector(),
                    vol.Optional(
                        "deye_work_mode_entity",
                        description={"suggested_value": _work_entity},
                    ): selector.EntitySelector(
                        selector.EntitySelectorConfig(domain="select")
                    ),
                    vol.Optional(
                        "deye_work_mode_load_first_option",
                        description=(_d := {"suggested_value": _c("deye_work_mode_load_first_option", "Load First")}),
                    ): _listed(_work_entity, _d),
                    vol.Optional(
                        "deye_work_mode_battery_first_option",
                        description=(_d := {"suggested_value": _c("deye_work_mode_battery_first_option", "Battery First")}),
                    ): _listed(_work_entity, _d),
                    vol.Optional(
                        "deye_force_charge_work_mode",
                        default=_c("deye_force_charge_work_mode", "battery_first"),
                    ): selector.SelectSelector(
                        selector.SelectSelectorConfig(
                            options=["load_first", "battery_first"],
                            translation_key="deye_force_charge_work_mode",
                            mode=selector.SelectSelectorMode.DROPDOWN,
                        )
                    ),
                    # (#827) System Work Mode — the EXPORT-POLICY selector
                    # (Selling First / Zero Export To Load / Zero Export To
                    # CT), a different register from the Work Mode above.
                    # With it configured, #778's spend half gains its first
                    # Deye actuator.
                    vol.Optional(
                        "deye_system_work_mode_control",
                        default=_c("deye_system_work_mode_control", False),
                    ): selector.BooleanSelector(),
                    vol.Optional(
                        "deye_system_work_mode_entity",
                        description={"suggested_value": _system_entity},
                    ): selector.EntitySelector(
                        selector.EntitySelectorConfig(domain="select")
                    ),
                    vol.Optional(
                        "deye_system_work_mode_selling_option",
                        description=(_d := {"suggested_value": _c("deye_system_work_mode_selling_option", "Selling First")}),
                    ): _listed(_system_entity, _d),
                    vol.Optional(
                        "deye_system_work_mode_zero_load_option",
                        description=(_d := {"suggested_value": _c("deye_system_work_mode_zero_load_option", "Zero Export To Load")}),
                    ): _listed(_system_entity, _d),
                    vol.Optional(
                        "deye_system_work_mode_zero_ct_option",
                        description=(_d := {"suggested_value": _c("deye_system_work_mode_zero_ct_option", "Zero Export To CT")}),
                    ): _listed(_system_entity, _d),
                }
                | {
                    vol.Optional(
                        f"deye_program_{n}_{kind}",
                        description={"suggested_value": _prog(n, kind)},
                    ): (
                        selector.EntitySelector(
                            selector.EntitySelectorConfig(domain="time")
                        )
                        if kind == "time"
                        else selector.EntitySelector(
                            selector.EntitySelectorConfig(domain=["number", "input_number"])
                        )
                        if kind == "soc"
                        else selector.EntitySelector(
                            selector.EntitySelectorConfig(domain="select")
                        )
                    )
                    for n in range(1, 7)
                    for kind in ("time", "soc", "charge")
                }
            ),
            errors=errors,
            description_placeholders={
                "platform": _platform,
            },
        )

    async def async_step_pv_naming(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """(#566) Name the per-PV-string sensors (East/South/West …).

        Only shown when ≥ 2 strings were discovered. Each field is labelled
        with its source sensor + live power so the user can tell which slot is
        which physical panel (the slots are ordered by the Energy-Dashboard
        solar-sensor list, not by compass direction).
        """
        # Reach the live coordinator's discovered slot -> source map.
        coordinator = _running_coordinator(self.config_entry)
        reader = getattr(coordinator, "_sensor_reader", None)
        pv_strings = dict(getattr(reader, "_pv_strings", {}) or {})

        # < 2 strings → nothing to name, skip straight on. Carry any
        # previously-saved names forward so this save (which replaces the whole
        # options dict via async_create_entry) does not erase them when the
        # step is skipped (e.g. discovery hasn't run yet). Mirrors the
        # ev_chargers carry-forward pattern above.
        if len(pv_strings) < 2:
            existing = self.config_entry.options.get("pv_string_names")
            if existing:
                self._data.setdefault("pv_string_names", existing)
            return await self.async_step_notifications()

        slots = sorted(pv_strings.keys())

        if user_input is not None:
            names = {
                slot: str(user_input.get(f"pv_name_{slot}", "") or "").strip()
                for slot in slots
            }
            # store only the non-empty ones; keep the key present so clearing
            # a name reverts to default
            self._data["pv_string_names"] = {
                s: v for s, v in names.items() if v
            }
            # (#566) Reached via the charger-menu shortcut → finalize NOW,
            # preserving every other saved option. The normal chain finishes
            # at notifications() with the fully-accumulated self._data; the
            # shortcut skipped those forms, so replacing options with self._data
            # would wipe them. Merge onto the existing options instead.
            if getattr(self, "_pv_naming_return", None) == "menu":
                merged = {
                    **self.config_entry.options,
                    "pv_string_names": self._data["pv_string_names"],
                }
                return self.async_create_entry(data=merged)
            return await self.async_step_notifications()

        current = {**self.config_entry.data, **self.config_entry.options}
        saved_names = current.get("pv_string_names", {}) or {}

        # Build the "which slot is which" mapping shown in the description,
        # and the per-slot text fields.
        mapping_lines = []
        schema_dict = {}
        for slot in slots:
            src = pv_strings[slot]
            if isinstance(src, (tuple, list)):
                src_label = " × ".join(str(x) for x in src) + " (V×I)"
                watts = None
            else:
                src_label = str(src)
                st = self.hass.states.get(src_label)
                try:
                    watts = finite_float(st.state) if st else None
                except (ValueError, TypeError):
                    watts = None
            w_txt = f" · {watts:.0f} W" if isinstance(watts, float) else ""
            n = slot.replace("pv", "")
            mapping_lines.append(f"• PV{n}  ←  {src_label}{w_txt}")
            # (#1214) a suggestion: with a default, an emptied name came
            # back, so it never went back to the default name
            schema_dict[vol.Optional(
                f"pv_name_{slot}",
                description={"suggested_value": saved_names.get(slot) or None},
            )] = selector.TextSelector()

        return self.async_show_form(
            step_id="pv_naming",
            data_schema=vol.Schema(schema_dict),
            description_placeholders={"mapping": "\n".join(mapping_lines)},
        )

    async def async_step_notifications(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle notification options."""
        errors: dict[str, str] = {}

        if user_input is not None:
            mobile_service = user_input.get("mobile_notification_service", "").strip()
            if user_input.get("enable_mobile_notifications", False) and mobile_service:
                svc_name = mobile_service.replace("notify.", "").split(".")[-1]
                if not (self.hass.services.has_service("notify", svc_name)
                        or self.hass.services.has_service("rest_command", svc_name)):
                    errors["mobile_notification_service"] = "service_not_found"

            if not errors:
                _merge_form_input(self, self._data, user_input)
                # #690 — async_create_entry REPLACES entry.options wholesale.
                # Carry forward every stored option this dialog does not own,
                # so a config-dialog save can't erase values written by
                # services / dashboard entities (grid_sign_user_flip,
                # battery_mode, vacation_mode, …). Flow-owned keys keep the
                # replace semantics (omitted from the form = cleared).
                carried = {
                    k: v
                    for k, v in (self.config_entry.options or {}).items()
                    if k not in OPTIONS_FLOW_OWNED_KEYS
                }
                # (#990) then what a page this dialog skipped had saved
                unshown = getattr(self, "_unshown", None) or {}
                # (#1054 follow-up) a charger removed in this dialog is
                # removed from ``entry.data`` too, or the start-up heal
                # restores it from there on the next reload.
                self._prune_removed_chargers_from_data()
                # (#1204) the batteries may have changed since the last page
                self._battery_draft_follows()
                return self.async_create_entry(
                    data=self._without_flat_wiring_of_removed_first(
                        {**carried, **unshown, **self._data}))

        current_config = {**self.config_entry.data, **self.config_entry.options}
        _c: Callable[[str, Any], Any]
        _c = lambda key, fb: self._cfg(current_config, key, fb)

        suggestions = {
            "enable_charger_notifications": _c("enable_charger_notifications", True),
            "enable_mobile_notifications": _c("enable_mobile_notifications", False),
            "mobile_notification_service": _c("mobile_notification_service", ""),
        }

        notify_services = [{"value": "", "label": _flow_text(self, "flow_none", "None")}]
        try:
            services_dict = self.hass.services.async_services()
            if "notify" in services_dict:
                for service in services_dict["notify"].keys():
                    notify_services.append({
                        "value": service,
                        "label": f"notify.{service}"
                    })
            if "rest_command" in services_dict:
                for service in services_dict["rest_command"].keys():
                    notify_services.append({
                        "value": service,
                        "label": f"rest_command.{service}"
                    })
            notify_services[1:] = sorted(notify_services[1:], key=lambda x: x["label"])
        except Exception as e:
            _LOGGER.warning(f"Failed to get notification services: {e}")

        return self.async_show_form(
            step_id="notifications",
            data_schema=vol.Schema({
                vol.Optional(
                    "enable_charger_notifications",
                    default=suggestions.get("enable_charger_notifications", True),
                ): selector.BooleanSelector(),
                vol.Optional(
                    "enable_mobile_notifications",
                    default=suggestions.get("enable_mobile_notifications", False),
                ): selector.BooleanSelector(),
                # (#1214) "None" is the empty value, which HA does not send:
                # a default put the old service back
                vol.Optional(
                    "mobile_notification_service",
                    description={"suggested_value": suggestions.get("mobile_notification_service") or None},
                ): selector.SelectSelector(
                    selector.SelectSelectorConfig(
                        options=cast(Any, notify_services),
                        mode=selector.SelectSelectorMode.DROPDOWN
                    )
                ),
            }),
            errors=errors
        )
