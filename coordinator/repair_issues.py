"""HA Repairs (issue_registry) helpers for SEM.

Thin wrappers over ``homeassistant.helpers.issue_registry``. Used as
the graceful-unavailability channel instead of log-spamming when
something is wrong with the user's setup. Each helper is idempotent —
calling ``raise_*`` multiple times only files one issue; ``clear_*``
on a non-existent issue is a no-op.

Translation keys live in ``strings.json`` under ``issues.<key>``;
add a matching entry when adding a new helper here.

Issues filed today:

  * ``sensor_unavailable_<entity_id>`` — a tracked sensor has been
    in ``unavailable`` / ``unknown`` for more than
    ``UNAVAILABLE_REPAIR_THRESHOLD_S`` seconds. Auto-clears on first
    successful read. The user sees one entry per sensor in
    Settings → System → Repairs.
  * ``no_forecast_integration`` — SEM looked for a Forecast.Solar /
    Solcast / OpenWeatherMap forecast entity at setup AND failed
    N retries during the first hours, so it never logged a
    one-shot info — now a Repair instead.
  * ``no_recorder`` — recorder integration not available, so
    ``async_seed_from_history`` cannot bootstrap EV / forecast
    history. Filed at setup, cleared if recorder appears later.
  * ``external_write_seen_<device>`` — a device whose external-control mode
    is ``observe`` took a write SEM did not make (#1079). Cleared the cycle
    the writes stop.
  * ``power_sensor_not_found_<source>`` — the Energy Dashboard counts the
    grid, solar or battery in kWh and SEM found no power sensor for it
    (#1188). Cleared the cycle a sensor is found.
  * ``half_grid_pair`` — only the grid import power sensor is set, export
    reads 0 W, and the export counter moved (#1238). Cleared the cycle the
    import half is no longer read alone.
  * ``unseen_power_row_<kind>`` — a second inverter or battery whose counter
    SEM set aside gained kWh that the power SEM reads does not explain
    (#1236). Cleared when no counter is set aside any more.
  * ``sensors_going_away`` — an automation, script, dashboard or helper of
    this home, or its Energy dashboard, uses a sensor the next release
    removes (#1522). Cleared when none does, and when SEM is unloaded.
  * ``features_going_away`` — a feature the next release removes is
    switched on here (#1529). Cleared when none is, and at unload.
  * ``actions_going_away`` — an automation, script or dashboard of this
    home calls an action the next release removes (#1529). Cleared when
    none does, and at unload.
  * ``settings_going_away`` — this home holds, for a setting no screen
    shows and the next release removes, another value than SEM's own
    (#1528). Cleared when none does, and when SEM is removed.
  * ``battery_charge_limit_not_put_back`` — the removed charge pacing left
    its cap on the battery's charge limit and SEM could not put the limit
    back within an hour (#1529). Cleared when the put-back is taken or the
    value is seen back.

The legacy log-channel feedback ("the solar_energy_management
component should handle unavailability gracefully instead of
spamming", 2026-06-06) drove this work.
"""
from __future__ import annotations

import logging
import re
import urllib.parse
from typing import Optional, Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir

from ..const import DOMAIN

_LOGGER = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

# How long a sensor must be in ``unavailable`` / ``unknown`` before
# we surface it as a Repair. Below this, we treat the gap as a
# transient flap (e.g. Huawei modbus over WiFi bouncing every
# 10-30 s) and stay silent — log channel was already demoted in
# v1.7.1-beta.9.
UNAVAILABLE_REPAIR_THRESHOLD_S: int = 300  # 5 minutes

# (#945) The two things that can be wrong with a charger's ENABLE surface,
# spelled once. They are the ``error`` detail of ``charger_actuation_failed``
# — the sentence the owner reads — and they name DIFFERENT faults, so the
# surface may not collapse them. Both are held on the wall clock above
# (class 86): a restart makes an entity absent for minutes, and five
# re-asserts that have not landed yet look exactly like a switch that
# refuses to hold.
ENABLE_UNREADABLE: str = (
    "enable switch unavailable/locked — cannot start charging")
ENABLE_WILL_NOT_HOLD: str = (
    "enable switch will not stay on — cannot start charging")


# ---------------------------------------------------------------------------
# Per-sensor unavailability
# ---------------------------------------------------------------------------


def _sensor_issue_id(entity_id: str) -> str:
    """Stable per-entity issue id."""
    return f"sensor_unavailable_{entity_id}"


def raise_sensor_unavailable(
    hass: HomeAssistant,
    entity_id: str,
    *,
    friendly_name: str | None = None,
    minutes_unavailable: int = 5,
) -> None:
    """File a repair when ``entity_id`` has been unavailable past the
    threshold. Idempotent — HA's issue_registry handles dedup."""
    try:
        ir.async_create_issue(
            hass,
            domain=DOMAIN,
            issue_id=_sensor_issue_id(entity_id),
            is_fixable=False,
            is_persistent=True,
            severity=ir.IssueSeverity.WARNING,
            translation_key="sensor_unavailable",
            learn_more_url=next_step_url("docs", "sensor_unavailable", **_versions(hass)),
            translation_placeholders={
                "entity_id": entity_id,
                "friendly_name": friendly_name or entity_id,
                "minutes": str(minutes_unavailable),
            },
        )
    except Exception as e:  # noqa: BLE001 — never fail the cycle over a repair
        _LOGGER.debug("issue_registry.create failed for %s: %s", entity_id, e)


def clear_sensor_unavailable(hass: HomeAssistant, entity_id: str) -> None:
    """Clear the repair when ``entity_id`` recovers. No-op when no
    issue is filed."""
    try:
        ir.async_delete_issue(hass, DOMAIN, _sensor_issue_id(entity_id))
    except Exception as e:  # noqa: BLE001
        _LOGGER.debug("issue_registry.delete failed for %s: %s", entity_id, e)


def _stale_issue_id(entity_id: str) -> str:
    """Stable per-entity issue id for a FROZEN (available-but-stale) sensor."""
    return f"sensor_stale_{entity_id}"


def raise_sensor_stale(
    hass: HomeAssistant,
    entity_id: str,
    *,
    friendly_name: str | None = None,
    minutes_stale: int = 10,
) -> None:
    """File a repair when a fast power ``entity_id`` is 'available' but has not
    updated past the freeze threshold (#589 W3). Idempotent."""
    try:
        ir.async_create_issue(
            hass,
            domain=DOMAIN,
            issue_id=_stale_issue_id(entity_id),
            is_fixable=False,
            is_persistent=True,
            severity=ir.IssueSeverity.WARNING,
            translation_key="sensor_stale",
            learn_more_url=next_step_url("docs", "sensor_stale", **_versions(hass)),
            translation_placeholders={
                "entity_id": entity_id,
                "friendly_name": friendly_name or entity_id,
                "minutes": str(minutes_stale),
            },
        )
    except Exception as e:  # noqa: BLE001 — never fail the cycle over a repair
        _LOGGER.debug("issue_registry.create (stale) failed for %s: %s", entity_id, e)


def clear_sensor_stale(hass: HomeAssistant, entity_id: str) -> None:
    """Clear the frozen-sensor repair when ``entity_id`` updates again."""
    try:
        ir.async_delete_issue(hass, DOMAIN, _stale_issue_id(entity_id))
    except Exception as e:  # noqa: BLE001
        _LOGGER.debug("issue_registry.delete (stale) failed for %s: %s", entity_id, e)


def _actuation_issue_id(device_id: str) -> str:
    return f"charger_actuation_failed_{device_id}"


def raise_charger_actuation_failed(
    hass: HomeAssistant,
    device_id: str,
    *,
    name: str,
    error: str,
) -> None:
    """File a repair when a charger rejects set-current commands repeatedly.

    #462 follow-up: a misconfigured control surface (e.g.
    ``number.set_value`` configured as the charger service, a renamed
    entity after an upstream integration update) made EVERY command fail
    with only per-cycle ERROR log lines as evidence. The user experience
    was "SEM doesn't react" with nothing actionable in the UI. Raised by
    ``CurrentControlDevice`` after 3 consecutive failures; cleared on the
    next successful write.
    """
    try:
        ir.async_create_issue(
            hass,
            domain=DOMAIN,
            issue_id=_actuation_issue_id(device_id),
            is_fixable=True,
            is_persistent=True,
            severity=ir.IssueSeverity.ERROR,
            translation_key="charger_actuation_failed",
            data={
                "copy_context": copy_context(
                    "charger_actuation_failed", reason=str(error or ""),
                    brand=str(name or ""), **_versions(hass)),
                # The flow step renders the diagnosis now, so it needs the
                # same placeholders the issue carries (#831 follow-up).
                "placeholders": {"name": name, "error": error},  # type: ignore[dict-item]  # Home Assistant keeps it as JSON
            },
            learn_more_url=next_step_url(
                "report", "charger_actuation_failed",
                reason=str(error or ""), brand=str(name or ""),
                **_versions(hass)),
            translation_placeholders={
                "name": name,
                "error": error,
            },
        )
    except Exception as e:  # noqa: BLE001 — never fail the cycle over a repair
        _LOGGER.debug("issue_registry.create failed for %s: %s", device_id, e)


def clear_charger_actuation_failed(hass: HomeAssistant, device_id: str) -> None:
    """Clear the actuation repair after a successful write."""
    try:
        ir.async_delete_issue(hass, DOMAIN, _actuation_issue_id(device_id))
    except Exception as e:  # noqa: BLE001
        _LOGGER.debug("issue_registry.delete failed for %s: %s", device_id, e)


# ── #831: every repair offers the next step ─────────────────────────────────
# A repair card is the one moment SEM has the user's attention WITH the
# context in hand. Two kinds of repair, two kinds of link — mixing them would
# flood the tracker with user-side misconfigurations:
#   docs   → "your setup needs attention": a TROUBLESHOOTING.md anchor.
#   report → "this looks like SEM's fault": a bug-report form with the
#            context prefilled (GitHub issue forms accept per-field prefill
#            by id). The user reviews and presses the button — or does not.
# Privacy is load-bearing: versions, repair key and reason travel; entity ids
# and diagnostics NEVER do (URLs are proxy-logged and truncate ~8 KB).

_REPO_URL = "https://github.com/traktore-org/sem-community"
_ENTITY_ID_RE = re.compile(
    r"\b(?:sensor|binary_sensor|number|switch|select|button|input_\w+|climate|"
    r"water_heater|light|cover)\.[a-z0-9_]+")

_GOING_AWAY_ANCHOR = "sem-tells-you-before-it-removes-something-you-use"
_SIGN_DIRECTION_ANCHOR = "the-direction-of-a-power-sensor-is-in-doubt"

#: docs-side repair key → TROUBLESHOOTING.md anchor. Pinned by
#: tests/test_831_repair_next_step.py — every anchor must resolve to a real
#: heading, the #219 lesson shape.
_DOCS_ANCHORS = {
    # (#1362) a hold by select would charge the battery from the grid
    "battery_hold_would_charge": "holding-the-battery-would-charge-it-from-the-grid",
    "battery_put_back_not_done": "the-battery-is-still-held-after-a-hold",
    # (#1417) devices that share one meter carry different prices
    "shared_meter_two_prices": "one-meter-shows-two-prices",
    # (#1487) the price SEM counts with is a stand-in
    "import_price_not_read": "sem-cannot-read-your-price",
    "export_price_not_read": "sem-cannot-read-your-price",
    "import_price_no_sensor": "sem-cannot-read-your-price",
    # (#1487) HA's Energy Dashboard and SEM hold two different typed prices
    "energy_dashboard_import_price_differs": "the-energy-dashboard-uses-another-price",
    "energy_dashboard_export_price_differs": "the-energy-dashboard-uses-another-price",
    # (#1369) the tank draws power but does not warm
    "heater_no_rise": "the-hot-water-tank-draws-power-but-does-not-warm",
    # (#1409) a load holds much more than the power the user set for it
    "set_power_exceeded": "a-load-draws-more-than-its-set-power",
    # (#1369) the user's stop sits below the Legionella target
    "legionella_below_stop": "legionella-cycle-not-running",
    # (#1396) the tank's own maximum is below the Legionella target
    "legionella_above_unit_max": "legionella-cycle-not-running",
    "sensor_unavailable": "a-configured-sensor-is-unavailable",
    # (#900) the options wizard pinned a brand install to the generic adapter
    "battery_platform_pinned_generic": "the-battery-platform-is-pinned-to-generic",
    "soc_zones_out_of_order": "your-battery-soc-zones-are-out-of-order",
    # (#911) the grid meters were guessed by name — set them explicitly
    "split_grid_guessed": "sem-guessed-your-grid-power-meters",
    # (#947) the guess was checked against the counters and failed
    "split_grid_rejected": "sem-could-not-find-your-grid-power-meters",
    # (#1079) another party writes to a device SEM drives: the next step is
    # the user's own external-control setting
    "external_write_seen": "another-party-writes-to-a-device",
    # (#1188) the dashboard counts a source in kWh; SEM found no power sensor
    "power_sensor_not_found": "sem-found-no-power-sensor",
    # (#1226) …for one inverter or battery, beside others that read
    "power_sensor_not_found_unit": "sem-found-no-power-sensor",
    "power_sensor_not_found_fixable": "sem-found-no-power-sensor",
    # (#1238) only the grid import sensor is set; the export counter moves
    "half_grid_pair": "sem-does-not-see-your-grid-export",
    # (#1236) a second inverter or battery's kWh is not inside the power read
    "unseen_power_row": "sem-does-not-see-all-your-solar-or-battery-power",
    # (#935) files from an install that came before this one
    "previous_install_leftovers": "files-from-a-previous-sem-install",
    "sensor_stale": "a-sensor-stopped-updating-stale",
    "no_forecast_integration": "no-solar-forecast-integration-found",
    "no_recorder": "the-recorder-is-not-available",
    "heat_pump_relay_unavailable": "heat-pump-sg-ready-relay-unavailable",
    "hot_water_entity_unavailable": "hot-water-switch-unavailable",
    "hot_water_temperature_sensor_unavailable":
        "hot-water-temperature-sensor-unavailable",
    "heat_pump_partial_sg_ready": "heat-pump-only-one-sg-ready-relay",
    "heat_pump_contact_values_missing": "heat-pump-sg-ready-contact-values",
    "charger_control_entity_broken": "a-charger-control-entity-is-broken",
    # (#915) a battery control SEM wrote never reflected the value
    "battery_control_write_not_taken": "a-battery-control-write-is-not-taken",
    # (#1544) battery entities the user picked that do not do what SEM needs
    "battery_option_not_listed": "a-battery-setting-does-not-fit",
    "battery_hold_option_wrong": "a-battery-setting-does-not-fit",
    "battery_limit_not_followed": "a-battery-setting-does-not-fit",
    # (#1346) the grid-charge select cannot be put back: its old option is gone
    "charge_select_stuck": "the-grid-charge-select-is-still-on",
    # KEBA has a dedicated deep-dive doc — richer than a troubleshooting
    # section, so the builder serves it whole (a full URL passes through).
    "keba_failsafe_active":
        "https://github.com/traktore-org/sem-community/blob/develop/docs/KEBA_FAILSAFE.md",
    "charger_failsafe_suspected": "your-wallbox-undoes-sems-stop-on-a-timer",
    # (#944) The stop war's stand-down — the fix is on the box or in the
    # other controller, never in SEM.
    "charger_stop_war_stand_down": "sem-stood-down-while-the-charger-kept-charging",
    # (#967) The measured draw does not fit the configured phase count.
    "charger_phase_count_mismatch":
        "the-charger-draws-on-a-different-number-of-phases-than-sem-believes",
    "battery_force_discharge_unsupported":
        "the-inverter-refuses-forced-discharge",
    # (#872) Same withdrawal, different culprit — the entity rather than the
    # device. Its own section, because the fix is a different one.
    "battery_force_discharge_entity_unstable":
        "the-battery-power-setpoint-keeps-going-unavailable",
    "deye_system_work_mode_invalid": "deye-system-work-mode-setup-cannot-be-used",
    "battery_operating_mode_unexpected":
        "the-battery-is-in-a-mode-sem-does-not-expect",
    # (#877) Two ways the rebuild button can come back short, two sections —
    # the fix for each is a different sensor.
    "battery_night_backfill_blocked":
        "sem-cannot-rebuild-your-battery-night-history",
    "battery_night_backfill_incomplete":
        "rebuilt-nights-cannot-see-what-the-grid-contributed",
    # (#882) A load set to current control aimed at a watt entity.
    "load_current_control_wrong_unit":
        "a-load-is-set-to-current-control-but-its-entity-is-in-watts",
    # (#896) The peak is driven by a load SEM does not control.
    "load_shed_futile": "the-grid-peak-is-driven-by-a-load-sem-does-not-control",
    # (#1419) Old automatically found loads, dropped at upgrade.
    "old_found_loads_removed": "sem-no-longer-uses-old-automatically-found-devices",
    # (#1419) A device SEM knew is a security device and left alone now.
    "security_devices_not_used": "sem-leaves-security-devices-alone",
    # (#1522, #1529) a sensor, a feature or an action the home uses goes in
    # the next release: one section for the three. The page keeps the three
    # older anchors, which a Repair raised by an older version links to.
    "sensors_going_away": _GOING_AWAY_ANCHOR,
    "sensors_going_away_more": _GOING_AWAY_ANCHOR,
    "features_going_away": _GOING_AWAY_ANCHOR,
    "settings_going_away": _GOING_AWAY_ANCHOR,
    "actions_going_away": _GOING_AWAY_ANCHOR,
    # (#1529) the removed charge pacing's cap could not be put back
    "battery_charge_limit_not_put_back":
        "the-batterys-charge-limit-was-not-put-back",
    "battery_charge_limit_not_put_back_unread":
        "the-batterys-charge-limit-was-not-put-back",
    # (#1525) the direction of a grid or battery power sensor is in doubt
    "sign_declared_disagrees": _SIGN_DIRECTION_ANCHOR,
    "sign_counters_win": _SIGN_DIRECTION_ANCHOR,
    "sign_sensors_swapped": _SIGN_DIRECTION_ANCHOR,
    "sign_declared_turned": _SIGN_DIRECTION_ANCHOR,
    "sign_learned_unsure": _SIGN_DIRECTION_ANCHOR,
    "sign_flip_disagrees": _SIGN_DIRECTION_ANCHOR,
}


def copy_context(key: str, *, reason: str = "", brand: str = "",
                 sem_version: str = "", ha_version: str = "") -> str:
    """The selectable text the RepairsFlow shows (#831) — same fields as the
    report URL, same privacy rule (the caller passes scrubbed reasons)."""
    lines = [f"Repair: {key}"]
    if brand:
        lines.append(f"Hardware: {brand}")
    if sem_version:
        lines.append(f"SEM: {sem_version}")
    if ha_version:
        lines.append(f"Home Assistant: {ha_version}")
    if reason:
        lines.append(f"Detail: {_ENTITY_ID_RE.sub('(entity)', str(reason))}")
    return "\n".join(lines)


def _docs_ref(sem_version: str) -> str:
    """(2.1 audit, item 7) A beta runs from develop; its docs anchors do not
    exist on main until the stable merge. Link the branch the running
    version came from, so a repair's deep link never 404s from a beta."""
    v = str(sem_version or "")
    return "develop" if ("beta" in v or "rc" in v or not v) else "main"


def next_step_url(kind: str, key: str, *, reason: str = "",
                  sem_version: str = "", ha_version: str = "",
                  brand: str = "") -> str:
    """The one builder — no call site hand-rolls a URL (#831).

    ``kind="docs"`` → a TROUBLESHOOTING anchor. ``kind="report"`` → the
    bug-report form, prefilled. Only FREE-TEXT fields are prefilled:
    ``inverter``/``charger`` are dropdowns and a value that does not exactly
    match an option renders empty — the brand rides the description line
    instead, where it survives any option-list rename.
    """
    if kind == "docs":
        anchor = _DOCS_ANCHORS.get(key, "")
        ref = _docs_ref(sem_version)
        if anchor.startswith("http"):
            return anchor.replace("/blob/develop/", f"/blob/{ref}/").replace(
                "/blob/main/", f"/blob/{ref}/")
        return f"{_REPO_URL}/blob/{ref}/docs/TROUBLESHOOTING.md#{anchor}"
    # Entity ids never enter a logged URL — scrub even when a reason string
    # embeds one (they routinely do; that is the card's job, not the URL's).
    clean_reason = _ENTITY_ID_RE.sub("(entity)", str(reason or ""))
    desc = f"Repair: {key}"
    if brand:
        desc += f" — {brand}"
    if clean_reason:
        desc += f" — {clean_reason}"
    q = urllib.parse.urlencode({
        "template": "bug_report.yml",
        "sem-version": sem_version or "",
        "ha-version": ha_version or "",
        "description": desc,
    })
    return f"{_REPO_URL}/issues/new?{q}"


def _versions(hass: HomeAssistant) -> dict[str, Any]:
    """SEM + HA versions for the report prefill, resolved in one place."""
    sem = ""
    try:
        integ = hass.data.get("integrations", {}).get(DOMAIN)
        v = getattr(integ, "version", None)
        sem = v if isinstance(v, str) else ""
    except Exception:  # noqa: BLE001
        sem = ""
    if not sem:
        try:
            v = hass.data.get(DOMAIN, {}).get("_manifest_version")
            sem = v if isinstance(v, str) else ""
        except Exception:  # noqa: BLE001
            sem = ""
    try:
        from homeassistant.const import __version__ as ha_ver
    except Exception:  # noqa: BLE001
        ha_ver = ""  # type: ignore[misc]  # only when Home Assistant has no version to import
    return {"sem_version": sem, "ha_version": ha_ver if isinstance(ha_ver, str) else ""}


def raise_split_grid_guessed(hass: HomeAssistant, *, import_entity: Any, export_entity: Any) -> None:
    """(#911) The grid meters were adopted by entity-name pattern with no
    device evidence. One persistent Repair naming both picks; cleared by a
    same-device pair, an explicit pair, or a rediscovery.

    (#947) This is now the SOFTER of two: SEM has candidates it is still
    checking against the energy counters. Raising it retires the harder one,
    because a pair cannot be both under test and already disproved."""
    try:
        ir.async_delete_issue(hass, DOMAIN, "split_grid_rejected")
    except Exception as e:  # noqa: BLE001
        _LOGGER.debug("issue_registry.delete (split_grid_rejected) failed: %s", e)
    try:
        ir.async_create_issue(
            hass,
            domain=DOMAIN,
            issue_id="split_grid_guessed",
            is_fixable=False,
            is_persistent=True,
            severity=ir.IssueSeverity.WARNING,
            translation_key="split_grid_guessed",
            learn_more_url=next_step_url("docs", "split_grid_guessed", **_versions(hass)),
            translation_placeholders={
                "import_entity": str(import_entity or "—"),
                "export_entity": str(export_entity or "—"),
            },
        )
    except Exception as e:  # noqa: BLE001
        _LOGGER.debug("issue_registry.create (split_grid_guessed) failed: %s", e)


def raise_split_grid_rejected(hass: HomeAssistant, *, import_entity: Any, export_entity: Any) -> None:
    """(#947) The counters have answered: these name-matched sensors do not
    track the grid energy counters, so they are not the meters and SEM is
    reporting NO grid power rather than a wrong one.

    A separate issue id from its softer sibling, which it retires — same
    entities, a different situation for the user, and one Repair must never
    quietly change its own story under a reader.
    """
    try:
        ir.async_delete_issue(hass, DOMAIN, "split_grid_guessed")
    except Exception as e:  # noqa: BLE001
        _LOGGER.debug("issue_registry.delete (split_grid_guessed) failed: %s", e)
    try:
        ir.async_create_issue(
            hass,
            domain=DOMAIN,
            issue_id="split_grid_rejected",
            is_fixable=False,
            is_persistent=True,
            severity=ir.IssueSeverity.ERROR,
            translation_key="split_grid_rejected",
            learn_more_url=next_step_url("docs", "split_grid_rejected", **_versions(hass)),
            translation_placeholders={
                "import_entity": str(import_entity or "—"),
                "export_entity": str(export_entity or "—"),
            },
        )
    except Exception as e:  # noqa: BLE001
        _LOGGER.debug("issue_registry.create (split_grid_rejected) failed: %s", e)


def raise_half_grid_pair(hass: HomeAssistant, *, import_entity: str, export_entity: Any) -> None:
    """(#1238) Only the grid IMPORT power sensor is set, so export reads 0 W,
    and the export counter shows that power went to the grid. Non-persistent:
    the reader proves it again after every start."""
    try:
        ir.async_create_issue(
            hass,
            domain=DOMAIN,
            issue_id="half_grid_pair",
            is_fixable=False,
            is_persistent=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key="half_grid_pair",
            learn_more_url=next_step_url("docs", "half_grid_pair", **_versions(hass)),
            translation_placeholders={
                "import_entity": str(import_entity or "—"),
                "export_entity": str(export_entity or "—"),
            },
        )
    except Exception as e:  # noqa: BLE001
        _LOGGER.debug("issue_registry.create (half_grid_pair) failed: %s", e)


def clear_half_grid_pair(hass: HomeAssistant) -> None:
    try:
        ir.async_delete_issue(hass, DOMAIN, "half_grid_pair")
    except Exception as e:  # noqa: BLE001
        _LOGGER.debug("issue_registry.delete (half_grid_pair) failed: %s", e)


def _unseen_row_issue_id(kind: str) -> str:
    return f"unseen_power_row_{kind}"


def raise_unseen_power_row(hass: HomeAssistant, kind: str, *,
                           energy_entity: str, power_entity: str) -> None:
    """(#1236) A counter SEM set aside (its device is read already, or a link
    SEM cannot place may hold it) gained kWh that the power SEM reads does
    not explain. Said, not fixed: a second power sensor could count the same
    watts twice. Non-persistent: the reader proves it again after a start."""
    try:
        ir.async_create_issue(
            hass,
            domain=DOMAIN,
            issue_id=_unseen_row_issue_id(kind),
            is_fixable=False,
            is_persistent=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key="unseen_power_row",
            learn_more_url=next_step_url("docs", "unseen_power_row", **_versions(hass)),
            translation_placeholders={
                "energy_entity": str(energy_entity or "—"),
                "power_entity": str(power_entity or "—"),
            },
        )
    except Exception as e:  # noqa: BLE001
        _LOGGER.debug("issue_registry.create (unseen_power_row_%s) failed: %s",
                      kind, e)


def clear_unseen_power_row(hass: HomeAssistant, kind: str) -> None:
    try:
        ir.async_delete_issue(hass, DOMAIN, _unseen_row_issue_id(kind))
    except Exception as e:  # noqa: BLE001
        _LOGGER.debug("issue_registry.delete (unseen_power_row_%s) failed: %s",
                      kind, e)


#: (#1525) The stories one sign Repair can tell.
SIGN_DECLARED_DISAGREES = "sign_declared_disagrees"
SIGN_FLIP_DISAGREES = "sign_flip_disagrees"
SIGN_DECLARED_TURNED = "sign_declared_turned"
SIGN_LEARNED_UNSURE = "sign_learned_unsure"
SIGN_COUNTERS_WIN = "sign_counters_win"
SIGN_SENSORS_SWAPPED = "sign_sensors_swapped"
_SIGN_ISSUE_PREFIX = "sign_direction_"


def _sign_issue_id(unit: str) -> str:
    """``unit``: ``grid``, ``battery`` (the one battery) or ``battery_b<N>``."""
    return f"{_SIGN_ISSUE_PREFIX}{unit}"


def raise_sign_direction(hass: HomeAssistant, unit: str, story: str, *,
                         sensor: Any) -> None:
    """(#1525) The direction of a grid or battery power sensor is in doubt.
    One Repair per unit; ``story`` picks its text. SEM turns nothing:

    * ``SIGN_DECLARED_DISAGREES``: read as the Energy settings say, and the
      kWh counters show the opposite;
    * ``SIGN_COUNTERS_WIN``: read as the counters show, and the Energy
      settings say the opposite;
    * ``SIGN_SENSORS_SWAPPED``: either, for a battery set up per direction;
    * ``SIGN_DECLARED_TURNED``: the user turned it in SEM, against them;
    * ``SIGN_FLIP_DISAGREES`` (#1593): the user turned it in SEM, and the
      counters contradict the sign in use since;
    * ``SIGN_LEARNED_UNSURE``: nothing fixed is declared, and the counters
      contradict the sign in use.

    Not persistent: the reader saves the counters' answer and says it again
    after a start."""
    if story == SIGN_DECLARED_DISAGREES:
        _key = "sign_declared_disagrees"
    elif story == SIGN_SENSORS_SWAPPED:
        _key = "sign_sensors_swapped"
    elif story == SIGN_COUNTERS_WIN:
        _key = "sign_counters_win"
    elif story == SIGN_DECLARED_TURNED:
        _key = "sign_declared_turned"
    elif story == SIGN_FLIP_DISAGREES:
        _key = "sign_flip_disagrees"
    else:
        _key = "sign_learned_unsure"
    try:
        ir.async_create_issue(
            hass,
            domain=DOMAIN,
            issue_id=_sign_issue_id(unit),
            is_fixable=False,
            is_persistent=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key=_key,
            learn_more_url=next_step_url("docs", _key, **_versions(hass)),
            translation_placeholders={
                "sensor": str(sensor or "—"),
            },
        )
    except Exception as e:  # noqa: BLE001 — never fail the cycle over a repair
        _LOGGER.debug("issue_registry.create (sign_direction_%s) failed: %s",
                      unit, e)


def clear_sign_direction(hass: HomeAssistant, unit: str) -> None:
    try:
        ir.async_delete_issue(hass, DOMAIN, _sign_issue_id(unit))
    except Exception as e:  # noqa: BLE001
        _LOGGER.debug("issue_registry.delete (sign_direction_%s) failed: %s",
                      unit, e)


def clear_other_sign_directions(hass: HomeAssistant, keep: dict[str, tuple[Any, ...]]) -> None:
    """(#1525, class 84) Clear every sign Repair but those of the units in
    ``keep``: a reader's first look drops what the one before it left."""
    keep_ids = {_sign_issue_id(u) for u in keep}
    try:
        gone = [issue_id for (domain, issue_id) in list(ir.async_get(hass).issues)
                if domain == DOMAIN and issue_id.startswith(_SIGN_ISSUE_PREFIX)
                and issue_id not in keep_ids]
        for issue_id in gone:
            ir.async_delete_issue(hass, DOMAIN, issue_id)
    except Exception as e:  # noqa: BLE001 — never fail the cycle over a repair
        _LOGGER.debug("sign Repair sweep failed: %s", e)


def clear_split_grid_guessed(hass: HomeAssistant) -> None:
    """Retire BOTH grid-guess notices — the question is settled."""
    for issue_id in ("split_grid_guessed", "split_grid_rejected"):
        try:
            ir.async_delete_issue(hass, DOMAIN, issue_id)
        except Exception as e:  # noqa: BLE001
            _LOGGER.debug("issue_registry.delete (%s) failed: %s", issue_id, e)


#: (#1188) The sources SEM reads from the Energy Dashboard. Each has its own
#: "no power sensor" Repair, so a home that misses two sees two.
POWER_SOURCES: tuple[str, ...] = ("grid", "solar", "battery")


def _power_not_found_issue_id(source: str) -> str:
    return f"power_sensor_not_found_{source}"


def raise_power_sensor_not_found(hass: HomeAssistant, source: str, *,
                                 energy_entity: str, beside: bool = False,
                                 rows: Any = None) -> bool:
    """(#1188) The Energy Dashboard counts this source in kWh, and SEM found
    no power sensor for it, so the source reads 0 W. Until now one log line
    said so. Non-persistent: the reader asks again after every start.

    (#1226) ``beside``: other inverters or batteries of the source are read,
    and only this one is not. Its own text sends the user to the Energy
    Dashboard only: the Config card pick stands for the whole source, so it
    would drop the units that read.

    (#1256) ``rows``: for a battery, every battery entity that is gone
    (``battery_sensor_check.battery_problems``). When SEM can re-point one,
    the Repair is fixable: its flow lets the user pick each replacement.

    True when the Repair was filed, so the caller tries again when not."""
    tr_key = "power_sensor_not_found"
    if beside:
        tr_key = "power_sensor_not_found_unit"
    fixable = bool(rows) and any(r.get("editable") for r in rows)
    placeholders = {"energy_entity": str(energy_entity or "—")}
    data: Any
    data = None
    if fixable:
        tr_key = "power_sensor_not_found_fixable"
        placeholders["missing"] = "\n".join(
            f"- {r.get('entity') or r.get('label')}" for r in rows)
        data = {"rows": [dict(r) for r in rows], "placeholders": dict(placeholders)}
    try:
        ir.async_create_issue(
            hass,
            domain=DOMAIN,
            issue_id=_power_not_found_issue_id(source),
            is_fixable=fixable,
            is_persistent=False,
            severity=ir.IssueSeverity.ERROR,
            translation_key=tr_key,
            learn_more_url=next_step_url("docs", tr_key, **_versions(hass)),
            translation_placeholders=placeholders,
            data=data,
        )
    except Exception as e:  # noqa: BLE001
        _LOGGER.debug("issue_registry.create (power_sensor_not_found_%s) "
                      "failed: %s", source, e)
        return False
    return True


def clear_power_sensor_not_found(hass: HomeAssistant, source: str) -> None:
    try:
        ir.async_delete_issue(hass, DOMAIN, _power_not_found_issue_id(source))
    except Exception as e:  # noqa: BLE001
        _LOGGER.debug("issue_registry.delete (power_sensor_not_found_%s) "
                      "failed: %s", source, e)


def raise_soc_zones_out_of_order(hass: HomeAssistant, *, priority: float, buffer: float,
                                  auto_start: float) -> None:
    """(#870) The three battery SOC zones are not in ascending order.

    Since #870 all three are settable anywhere in 5..100, because the old
    minimums were enforcing the ordering by accident and made a perfectly
    reasonable 20/30/50 layout impossible. ``decide.soc_zone`` sorts them
    so the boundaries still mean what the numbers say and no zone is ever
    skipped — but a user who wrote them out of order made a mistake, and
    silently repairing a mistake teaches nothing. Say so, once, naming
    what they set and what SEM is therefore using."""
    lo, mid, hi = sorted((float(priority), float(buffer), float(auto_start)))
    try:
        ir.async_create_issue(
            hass,
            domain=DOMAIN,
            issue_id="soc_zones_out_of_order",
            is_fixable=False,
            is_persistent=True,
            severity=ir.IssueSeverity.WARNING,
            translation_key="soc_zones_out_of_order",
            learn_more_url=next_step_url("docs", "soc_zones_out_of_order",
                                         **_versions(hass)),
            translation_placeholders={
                "priority": f"{float(priority):g}",
                "buffer": f"{float(buffer):g}",
                "auto_start": f"{float(auto_start):g}",
                "used": f"{lo:g} / {mid:g} / {hi:g}",
            },
        )
    except Exception as e:  # noqa: BLE001 — never fail the cycle over a repair
        _LOGGER.debug("issue_registry.create (soc_zones_out_of_order): %s", e)


def clear_soc_zones_out_of_order(hass: HomeAssistant) -> None:
    try:
        ir.async_delete_issue(hass, DOMAIN, "soc_zones_out_of_order")
    except Exception as e:  # noqa: BLE001
        _LOGGER.debug("issue_registry.delete (soc_zones_out_of_order): %s", e)


def raise_battery_platform_pinned_generic(hass: HomeAssistant, *, brand: str) -> None:
    """(#900) The battery platform is explicitly ``generic`` on an install
    whose ``brand`` integration is loaded — the wizard's old default put it
    there. One persistent Repair; cleared when the option changes."""
    try:
        ir.async_create_issue(
            hass,
            domain=DOMAIN,
            issue_id="battery_platform_pinned_generic",
            is_fixable=False,
            is_persistent=True,
            severity=ir.IssueSeverity.WARNING,
            translation_key="battery_platform_pinned_generic",
            learn_more_url=next_step_url("docs", "battery_platform_pinned_generic", **_versions(hass)),
            translation_placeholders={"brand": brand},
        )
    except Exception as e:  # noqa: BLE001 — never fail the cycle over a repair
        _LOGGER.debug("issue_registry.create failed for pinned platform: %s", e)


def clear_battery_platform_pinned_generic(hass: HomeAssistant) -> None:
    try:
        ir.async_delete_issue(hass, DOMAIN, "battery_platform_pinned_generic")
    except Exception:  # noqa: BLE001
        pass


def _operating_mode_issue_id(entity_id: str) -> str:
    return f"battery_operating_mode_unexpected_{entity_id}"


def raise_battery_operating_mode_unexpected(hass: HomeAssistant, entity_id: str,
                                            *, mode: str, expected: str) -> None:
    """(#845) The inverter's operating-policy selector is in a mode SEM's
    model does not expect. Observe-only: not fixable in-app, because a
    deliberate ``fully_fed_to_grid`` is a legitimate choice SEM must not
    fight — the Repair names the disagreement and the user decides."""
    try:
        ir.async_create_issue(
            hass, domain=DOMAIN,
            issue_id=_operating_mode_issue_id(entity_id),
            is_fixable=False, is_persistent=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key="battery_operating_mode_unexpected",
            translation_placeholders={
                "entity_id": entity_id, "mode": str(mode),
                "expected": str(expected),
            },
            learn_more_url=next_step_url(
                "docs", "battery_operating_mode_unexpected",
                **_versions(hass)),
        )
    except Exception as e:  # noqa: BLE001
        _LOGGER.debug("issue_registry.create failed for %s: %s", entity_id, e)


def clear_battery_operating_mode_unexpected(hass: HomeAssistant, entity_id: str) -> None:
    try:
        ir.async_delete_issue(hass, DOMAIN, _operating_mode_issue_id(entity_id))
    except Exception as e:  # noqa: BLE001
        _LOGGER.debug("issue_registry.delete failed for %s: %s", entity_id, e)


def _work_mode_issue_id(entity_id: str) -> str:
    return f"deye_system_work_mode_invalid_{entity_id}"


def raise_deye_system_work_mode_invalid(hass: HomeAssistant, entity_id: str,
                                        *, reason: str) -> None:
    """(#827, 2.1 audit) A System Work Mode setup SEM cannot use — the reason
    used to land in a private attribute nobody reads."""
    try:
        ir.async_create_issue(
            hass, domain=DOMAIN,
            issue_id=_work_mode_issue_id(entity_id),
            is_fixable=False, is_persistent=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key="deye_system_work_mode_invalid",
            translation_placeholders={"entity_id": entity_id, "reason": reason},
            learn_more_url=next_step_url("docs", "deye_system_work_mode_invalid",
                                         **_versions(hass)),
        )
    except Exception as e:  # noqa: BLE001
        _LOGGER.debug("issue_registry.create failed for %s: %s", entity_id, e)


def clear_deye_system_work_mode_invalid(hass: HomeAssistant, entity_id: str) -> None:
    try:
        ir.async_delete_issue(hass, DOMAIN, _work_mode_issue_id(entity_id))
    except Exception as e:  # noqa: BLE001
        _LOGGER.debug("issue_registry.delete failed for %s: %s", entity_id, e)


def _failsafe_issue_id(device_id: str) -> str:
    return f"charger_failsafe_suspected_{device_id}"


def raise_charger_failsafe_suspected(
    hass: HomeAssistant, device_id: str, *, name: str, interval_s: float,
) -> None:
    """(#823) The box re-enabled itself on a CONSTANT interval after SEM's
    stop — a charger-side failsafe/controller-timeout fallback. SEM cannot
    write failsafe registers on a generic charger and must not guess register
    numbers; the fix is a one-time change on the box, so this is instruction,
    not war (#763)."""
    try:
        ir.async_create_issue(
            hass, domain=DOMAIN,
            issue_id=_failsafe_issue_id(device_id),
            is_fixable=False, is_persistent=True,
            severity=ir.IssueSeverity.WARNING,
            translation_key="charger_failsafe_suspected",
            learn_more_url=next_step_url("docs", "charger_failsafe_suspected", **_versions(hass)),
            translation_placeholders={
                "name": name, "interval_s": str(int(interval_s)),
            },
        )
    except Exception as e:  # noqa: BLE001
        _LOGGER.debug("issue_registry.create failed for %s: %s", device_id, e)


def clear_charger_failsafe_suspected(hass: HomeAssistant, device_id: str) -> None:
    try:
        ir.async_delete_issue(hass, DOMAIN, _failsafe_issue_id(device_id))
    except Exception as e:  # noqa: BLE001
        _LOGGER.debug("issue_registry.delete failed for %s: %s", device_id, e)


def _hold_charges_issue_id(entity_id: str) -> str:
    return f"battery_hold_would_charge_{entity_id}"


def raise_battery_hold_would_charge(hass: HomeAssistant, entity_id: str, *,
                                    hold_entity: str, state: str) -> None:
    """(#1362) SEM holds the battery with a mode select, but the charge
    source shows an option that lets the inverter charge from the grid in
    that mode, and no option is surely without the grid. SEM does not hold;
    the user picks the charge source. Clears itself once a hold can run."""
    try:
        ir.async_create_issue(
            hass, domain=DOMAIN,
            issue_id=_hold_charges_issue_id(entity_id),
            is_fixable=False, is_persistent=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key="battery_hold_would_charge",
            translation_placeholders={
                "entity_id": entity_id, "hold_entity": hold_entity,
                "state": str(state),
            },
            learn_more_url=next_step_url(
                "docs", "battery_hold_would_charge", **_versions(hass)),
        )
    except Exception as e:  # noqa: BLE001
        _LOGGER.debug("issue_registry.create failed for %s: %s", entity_id, e)


def clear_battery_hold_would_charge(hass: HomeAssistant, entity_id: str) -> None:
    try:
        ir.async_delete_issue(hass, DOMAIN, _hold_charges_issue_id(entity_id))
    except Exception as e:  # noqa: BLE001
        _LOGGER.debug("issue_registry.delete failed for %s: %s", entity_id, e)


def raise_battery_put_back_not_done(hass: HomeAssistant, *, entity_id: str,
                                    back: str, shown: str) -> None:
    """(#1362, 28.12.2026) SEM held the battery through a mode select and
    put the select back as often as it may. The battery still gives the
    house nothing: the select shows the hold option again, or it shows the
    old option and the inverter did not follow (a cloud that took the write
    and never passed it on). The user sets it by hand. One Repair for the
    entry; cleared once the battery gives power or the select is changed."""
    try:
        ir.async_create_issue(
            hass, domain=DOMAIN, issue_id="battery_put_back_not_done",
            is_fixable=False, is_persistent=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key="battery_put_back_not_done",
            translation_placeholders={
                "entity_id": entity_id, "back": str(back), "shown": str(shown),
            },
            learn_more_url=next_step_url(
                "docs", "battery_put_back_not_done", **_versions(hass)),
        )
    except Exception as e:  # noqa: BLE001
        _LOGGER.debug("issue_registry.create failed for %s: %s", entity_id, e)


def clear_battery_put_back_not_done(hass: HomeAssistant) -> None:
    try:
        ir.async_delete_issue(hass, DOMAIN, "battery_put_back_not_done")
    except Exception as e:  # noqa: BLE001
        _LOGGER.debug("issue_registry.delete failed: %s", e)


def _battery_force_discharge_issue_id(entity_id: str) -> str:
    return f"battery_force_discharge_unsupported_{entity_id}"


def raise_battery_force_discharge_unsupported(
    hass: HomeAssistant,
    entity_id: str,
    *,
    error: str,
    unstable: bool = False,
) -> None:
    """File a repair when the battery refuses the forcible-discharge write.

    (#840) @RienduPre's Growatt exposes the setpoint entity but its firmware
    does not implement the write, so every attempt was rejected — 2,364 log
    lines in nineteen hours. SEM now stops asking after three refusals, but
    stopping quietly would trade one silent failure for another: the user
    configured battery-to-grid export and it would simply never happen.

    #799's lesson applies — a log line is not a surface. Raised once the
    capability is withdrawn; cleared the moment a write succeeds again.

    (#872) ``unstable`` picks the OTHER story. One repair was covering two
    faults, and its text asserted the wrong one outright — *"the inverter's
    firmware simply does not implement writing that register"* — while SEM's
    own unit check had been refusing the same entity on other cycles. That
    reads as a verdict, and it sent Rien to his firmware when the actionable
    fault was an entity going unavailable. Same issue_id either way, so a
    case that turns out to be the other one REPLACES its repair instead of
    leaving a contradictory pair on the Repairs page.
    """
    try:
        # Both keys spelled out: the #831 scanner classifies repairs by
        # reading the literals in this file, and a computed key is a repair
        # nobody has decided a next step for.
        if unstable:
            _key = "battery_force_discharge_entity_unstable"
            _url = next_step_url(
                "docs", "battery_force_discharge_entity_unstable",
                **_versions(hass))
        else:
            _key = "battery_force_discharge_unsupported"
            _url = next_step_url(
                "docs", "battery_force_discharge_unsupported",
                **_versions(hass))
        ir.async_create_issue(
            hass,
            domain=DOMAIN,
            issue_id=_battery_force_discharge_issue_id(entity_id),
            is_fixable=False,
            is_persistent=True,
            severity=ir.IssueSeverity.WARNING,
            translation_key=_key,
            learn_more_url=_url,
            translation_placeholders={
                "entity_id": entity_id,
                "error": error,
            },
        )
    except Exception as e:  # noqa: BLE001 — never fail the cycle over a repair
        _LOGGER.debug("issue_registry.create failed for %s: %s", entity_id, e)


def clear_battery_force_discharge_unsupported(
    hass: HomeAssistant, entity_id: str,
) -> None:
    """Clear it once the device accepts a setpoint again."""
    try:
        ir.async_delete_issue(
            hass, DOMAIN, _battery_force_discharge_issue_id(entity_id))
    except Exception as e:  # noqa: BLE001
        _LOGGER.debug("issue_registry.delete failed for %s: %s", entity_id, e)


def _load_unit_issue_id(device_id: str) -> str:
    return f"load_current_control_wrong_unit_{device_id}"


def clear_load_current_control_wrong_unit(
    hass: HomeAssistant, device_id: str,
) -> None:
    """Clear the #882 repair.

    Its RAISE is gone: #882 could only warn that a load set to "current"
    control pointed at a POWER entity, because SEM had no class that
    writes watts. #880 built one, so that pairing is now driven instead of
    refused. The clear stays — an install upgrading from a beta that
    raised it must not keep a standing repair for something that works.
    """
    try:
        ir.async_delete_issue(hass, DOMAIN, _load_unit_issue_id(device_id))
    except Exception as e:  # noqa: BLE001
        _LOGGER.debug("issue_registry.delete failed for %s: %s", device_id, e)


_BACKFILL_ISSUE_ID = "battery_night_backfill_needs_sensors"


def raise_battery_night_backfill_blocked(
    hass: HomeAssistant,
    *,
    missing: str,
) -> None:
    """The user pressed the button and SEM cannot rebuild anything (#877).

    A person who presses "Rebuild from history" is asking a direct question
    and deserves a direct answer that OUTLIVES the moment. A notification is
    dismissed and gone; the missing sensor is not. Rule, 31.08: *"if a user
    presses the button and not all requirements are met it should create a
    repair"* — so the refusal goes where unfinished setup lives, with a docs
    anchor that says which sensor and why.

    Cleared the moment a rebuild succeeds with every leg accounted for.
    """
    try:
        ir.async_create_issue(
            hass,
            domain=DOMAIN,
            issue_id=_BACKFILL_ISSUE_ID,
            is_fixable=False,
            is_persistent=True,
            severity=ir.IssueSeverity.WARNING,
            translation_key="battery_night_backfill_blocked",
            learn_more_url=next_step_url(
                "docs", "battery_night_backfill_blocked", **_versions(hass)),
            translation_placeholders={"missing": missing},
        )
    except Exception as e:  # noqa: BLE001 — never fail a service over a repair
        _LOGGER.debug("issue_registry.create failed for backfill: %s", e)


def raise_battery_night_backfill_incomplete(
    hass: HomeAssistant,
    *,
    missing: str,
    unbalanced: int,
    recovered: int,
) -> None:
    """It rebuilt, but the nights under-state the house (#877).

    A DIFFERENT fault from the one above and deliberately a different card:
    #872 is the lesson that one repair covering two faults ends up asserting
    the wrong one. Here the rebuild worked — what is missing is the evidence
    to tell how much of each night the GRID carried, so every reconstructed
    night reports only what the battery gave. The estimate reads low, which
    is the unsafe direction, and the user can fix it by adding a sensor.

    Same issue_id as the blocked case: an install that gains its discharge
    counter and then hits this one REPLACES its card rather than collecting
    two contradictory ones.
    """
    try:
        ir.async_create_issue(
            hass,
            domain=DOMAIN,
            issue_id=_BACKFILL_ISSUE_ID,
            is_fixable=False,
            is_persistent=True,
            severity=ir.IssueSeverity.WARNING,
            translation_key="battery_night_backfill_incomplete",
            learn_more_url=next_step_url(
                "docs", "battery_night_backfill_incomplete",
                **_versions(hass)),
            translation_placeholders={
                "missing": missing,
                "unbalanced": str(unbalanced),
                "recovered": str(recovered),
            },
        )
    except Exception as e:  # noqa: BLE001
        _LOGGER.debug("issue_registry.create failed for backfill: %s", e)


def clear_battery_night_backfill(hass: HomeAssistant) -> None:
    """Cleared on a rebuild that accounted for every leg."""
    try:
        ir.async_delete_issue(hass, DOMAIN, _BACKFILL_ISSUE_ID)
    except Exception as e:  # noqa: BLE001
        _LOGGER.debug("issue_registry.delete failed for backfill: %s", e)


def _stop_unenforceable_issue_id(device_id: str) -> str:
    return f"charger_stop_unenforceable_{device_id}"


def raise_charger_stop_unenforceable(
    hass: HomeAssistant,
    device_id: str,
    *,
    name: str,
    power_w: float,
    entity: str,
) -> None:
    """File a repair when NOTHING SEM can call will stop this charger (#627).

    Distinct from ``charger_actuation_failed``, which means a command was
    sent and rejected. Here no command exists to send: the charger was
    configured with only a current-control ``number.*`` entity whose minimum
    is 6 A, so the 0 A stop is unwritable (#487) and no brand stop mechanism
    is configured either. SEM keeps asking; the car keeps charging.

    That is worth a hard ERROR rather than a log line, because the power has
    to come from somewhere: onkelfu's install pulled 4.1 kW for hours with
    3.5 kW of it out of the house batteries, at night, with the charger set
    to *off*. Cleared as soon as the charger stops drawing.
    """
    try:
        ir.async_create_issue(
            hass,
            domain=DOMAIN,
            issue_id=_stop_unenforceable_issue_id(device_id),
            is_fixable=True,
            is_persistent=True,
            severity=ir.IssueSeverity.ERROR,
            translation_key="charger_stop_unenforceable",
            data={
                "copy_context": copy_context(
                    "charger_stop_unenforceable",
                    reason=f"stop unenforceable at {power_w:.0f} W",
                    brand=str(name or ""), **_versions(hass)),
                "placeholders": {  # type: ignore[dict-item]  # Home Assistant keeps it as JSON
                    "name": name,
                    "power": f"{power_w:.0f}",
                    "entity": entity,
                },
            },
            learn_more_url=next_step_url(
                "report", "charger_stop_unenforceable",
                reason=f"stop unenforceable at {power_w:.0f} W", brand=str(name or ""),
                **_versions(hass)),
            translation_placeholders={
                "name": name,
                "power": f"{power_w:.0f}",
                "entity": entity,
            },
        )
    except Exception as e:  # noqa: BLE001 — never fail the cycle over a repair
        _LOGGER.debug("issue_registry.create failed for %s: %s", device_id, e)


def clear_charger_stop_unenforceable(hass: HomeAssistant, device_id: str) -> None:
    """Clear the #627 repair once the charger is no longer drawing."""
    try:
        ir.async_delete_issue(hass, DOMAIN, _stop_unenforceable_issue_id(device_id))
    except Exception as e:  # noqa: BLE001
        _LOGGER.debug("issue_registry.delete failed for %s: %s", device_id, e)


def _stop_war_stand_down_issue_id(device_id: str) -> str:
    return f"charger_stop_war_stand_down_{device_id}"


def raise_charger_stop_war_stand_down(
    hass: HomeAssistant,
    device_id: str,
    *,
    name: str,
    power_w: float,
    minutes: float,
) -> None:
    """(#944) SEM stood down from a stop war (#763) and the car still draws.

    The #627 repair's sibling with the opposite cause: there no stop
    mechanism exists; here one exists and WORKS — every stop took — and the
    box undid it each time, by its own auto-start or on another controller's
    command. Standing down is right for the car; doing it with only a log
    line left an owner to find out from a draining house battery, 80 minutes
    in (PROD 10.09.2026).

    Not persistent: the ceasefire lives in the reconciler's memory and a
    restart forgets it, so the notice must not outlive it.
    """
    try:
        ir.async_create_issue(
            hass,
            domain=DOMAIN,
            issue_id=_stop_war_stand_down_issue_id(device_id),
            is_fixable=False,
            is_persistent=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key="charger_stop_war_stand_down",
            learn_more_url=next_step_url(
                "docs", "charger_stop_war_stand_down", **_versions(hass)),
            translation_placeholders={
                "name": name,
                "power": f"{power_w:.0f}",
                "minutes": str(max(1, int(round(minutes)))),
            },
        )
    except Exception as e:  # noqa: BLE001 — never fail the cycle over a repair
        _LOGGER.debug("issue_registry.create failed for %s: %s", device_id, e)


def clear_charger_stop_war_stand_down(hass: HomeAssistant, device_id: str) -> None:
    """(#944) The draw stopped, the war ended, or SEM is stopping again."""
    try:
        ir.async_delete_issue(hass, DOMAIN, _stop_war_stand_down_issue_id(device_id))
    except Exception as e:  # noqa: BLE001
        _LOGGER.debug("issue_registry.delete failed for %s: %s", device_id, e)


def _phase_mismatch_issue_id(device_id: str) -> str:
    return f"charger_phase_count_mismatch_{device_id}"


def raise_charger_phase_count_mismatch(
    hass: HomeAssistant,
    device_id: str,
    *,
    name: str,
    believed: int,
    measured: int,
    watts_per_amp: float,
    nominal_wpa: float,
    samples: int,
) -> None:
    """(#967) The draw SEM measured does not fit the phase count it converts
    with — and SEM has been converting with it anyway.

    Every amp SEM commands is ``watts ÷ (phases × volts)``, so this one
    number sets the charge current, the planner's minimum, and the peak
    guard's headroom. Believing 3 where 1 is true starves the car (@alexmc1510
    got 6 A of a 5 kW budget); believing 1 where 3 is true commands three
    times the watts SEM thinks it bought, straight through a peak limit. The
    learner has always been able to see this — a refused sample named
    ``phase_belief`` IS the observation — and spent it as a rejection.
    """
    try:
        ir.async_create_issue(
            hass,
            domain=DOMAIN,
            issue_id=_phase_mismatch_issue_id(device_id),
            is_fixable=False,
            is_persistent=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key="charger_phase_count_mismatch",
            learn_more_url=next_step_url(
                "docs", "charger_phase_count_mismatch", **_versions(hass)),
            translation_placeholders={
                "name": name,
                "believed": str(int(believed)),
                "measured": str(int(measured)),
                "watts_per_amp": f"{float(watts_per_amp):.0f}",
                "nominal": f"{float(nominal_wpa):.0f}",
                "cycles": str(int(samples)),
            },
        )
    except Exception as e:  # noqa: BLE001 — never fail the cycle over a repair
        _LOGGER.debug("issue_registry.create failed for %s: %s", device_id, e)


def clear_charger_phase_count_mismatch(hass: HomeAssistant, device_id: str) -> None:
    """(#967) The count was corrected, or the draw started fitting it."""
    try:
        ir.async_delete_issue(hass, DOMAIN, _phase_mismatch_issue_id(device_id))
    except Exception as e:  # noqa: BLE001
        _LOGGER.debug("issue_registry.delete failed for %s: %s", device_id, e)


def _soc_cap_issue_id(device_id: str) -> str:
    return f"soc_cap_unenforceable_{device_id}"


def raise_soc_cap_unenforceable(
    hass: HomeAssistant,
    device_id: str,
    *,
    name: str,
    target_soc: float,
) -> None:
    """File a repair when an SOC-% charge target can't be enforced (#526).

    A charger set to a ``%`` target needs a readable vehicle SOC to stop
    exactly at the cap. When the car isn't reporting SOC (asleep / no real
    sensor — the dashboard may still show an *estimated* SOC, which SEM
    deliberately ignores for the cap), the stop lands approximately: from the
    last real reading of the session SEM counts delivered energy and stops on
    that measured total, so the overshoot is only what the car took since the
    reading. With no reading at all this session (or a restart mid-charge)
    there is nothing to count from and it runs to the car's own taper — the
    case that surprised RienduPre ("car charged past 80%"). Surface it as a
    persistent, actionable repair instead of silently overshooting. Cleared
    the moment a real SOC reading returns (or the target is no longer
    SOC-based).

    (#708) Raised per charger and gated on THIS charger's connection state at
    the call site — see ``coordinator._maybe_warn_soc_cap``.
    """
    try:
        ir.async_create_issue(
            hass,
            domain=DOMAIN,
            issue_id=_soc_cap_issue_id(device_id),
            is_fixable=True,
            is_persistent=True,
            severity=ir.IssueSeverity.WARNING,
            translation_key="soc_cap_unenforceable",
            data={
                "copy_context": copy_context(
                    "soc_cap_unenforceable",
                    reason=f"SOC cap {target_soc:.0f}% unenforceable",
                    brand=str(name or ""), **_versions(hass)),
                "placeholders": {  # type: ignore[dict-item]  # Home Assistant keeps it as JSON
                    "name": name,
                    "target": f"{target_soc:.0f}",
                },
            },
            learn_more_url=next_step_url(
                "report", "soc_cap_unenforceable",
                reason=f"SOC cap {target_soc:.0f}% unenforceable", brand=str(name or ""),
                **_versions(hass)),
            translation_placeholders={
                "name": name,
                "target": f"{target_soc:.0f}",
            },
        )
    except Exception as e:  # noqa: BLE001 — never fail the cycle over a repair
        _LOGGER.debug("issue_registry.create failed for %s: %s", device_id, e)


def clear_soc_cap_unenforceable(hass: HomeAssistant, device_id: str) -> None:
    """Clear the SOC-cap repair once a real SOC reading is back."""
    try:
        ir.async_delete_issue(hass, DOMAIN, _soc_cap_issue_id(device_id))
    except Exception as e:  # noqa: BLE001
        _LOGGER.debug("issue_registry.delete failed for %s: %s", device_id, e)


# ---------------------------------------------------------------------------
# Setup-time integration checks (once per setup)
# ---------------------------------------------------------------------------


def raise_load_shed_futile(hass: HomeAssistant, *, grid_import_kw: float,
                           target_kw: float, uncontrolled_kw: float,
                           managed_charger_kw: float = 0.0) -> None:
    """(#896) Shedding everything SEM may shed would still leave the meter
    above the target: the peak belongs to a load SEM does not control. Filed
    once per episode instead of shedding the house (forum #30)."""
    try:
        ir.async_create_issue(
            hass,
            domain=DOMAIN,
            issue_id="load_shed_futile",
            is_fixable=False,
            is_persistent=True,
            severity=ir.IssueSeverity.WARNING,
            translation_key="load_shed_futile",
            learn_more_url=next_step_url("docs", "load_shed_futile", **_versions(hass)),
            translation_placeholders={
                "grid_import_kw": f"{grid_import_kw:.1f}",
                "target_kw": f"{target_kw:.1f}",
                "uncontrolled_kw": f"{uncontrolled_kw:.1f}",
                "managed_charger_kw": f"{managed_charger_kw:.1f}",
            },
        )
    except Exception as e:  # noqa: BLE001
        _LOGGER.debug("issue_registry.create load_shed_futile failed: %s", e)


def clear_load_shed_futile(hass: HomeAssistant) -> None:
    try:
        ir.async_delete_issue(hass, DOMAIN, "load_shed_futile")
    except Exception as e:  # noqa: BLE001
        _LOGGER.debug("issue_registry.delete load_shed_futile failed: %s", e)


def raise_old_found_loads_removed(hass: HomeAssistant, names: list[Any]) -> None:
    """(#1419) Old builds found loads by name (any ``switch.*`` next to a
    power sensor) and stored them. Nobody could see or set them, and the peak
    shed switched them off — a camera's "enabled" switch among them. They
    are not loaded any more; this names them once so a wanted one can be
    added back with Add a device."""
    try:
        ir.async_create_issue(
            hass,
            domain=DOMAIN,
            issue_id="old_found_loads_removed",
            is_fixable=False,
            is_persistent=True,
            severity=ir.IssueSeverity.WARNING,
            translation_key="old_found_loads_removed",
            learn_more_url=next_step_url("docs", "old_found_loads_removed", **_versions(hass)),
            translation_placeholders={"names": ", ".join(str(n) for n in names)},
        )
    except Exception as e:  # noqa: BLE001
        _LOGGER.debug("issue_registry.create old_found_loads_removed failed: %s", e)


def raise_security_devices_not_used(hass: HomeAssistant, names: list[Any]) -> None:
    """(#1419) Devices SEM listed or controlled before are security devices
    (a camera, alarm panel, siren or the device's own lock). SEM leaves them
    alone now; this names them so nothing disappears silently."""
    try:
        ir.async_create_issue(
            hass,
            domain=DOMAIN,
            issue_id="security_devices_not_used",
            is_fixable=False,
            is_persistent=True,
            severity=ir.IssueSeverity.WARNING,
            translation_key="security_devices_not_used",
            learn_more_url=next_step_url("docs", "security_devices_not_used", **_versions(hass)),
            translation_placeholders={"names": ", ".join(str(n) for n in names)},
        )
    except Exception as e:  # noqa: BLE001
        _LOGGER.debug("issue_registry.create security_devices_not_used failed: %s", e)


#: (#1522) the going-away notice lists this many sensors, then counts the rest
GOING_AWAY_MAX_LINES: int = 10


def raise_sensors_going_away(hass: HomeAssistant, *, version: str, uses: list[Any]) -> None:
    """(#1522) Sensors this home uses will be removed in SEM ``version``.
    ``uses``: ``(entity_id, places)`` rows, ``places`` naming where the
    sensor is used ("automation", "script", "dashboard", "energy",
    "helper: <name>"). One Repair for all of them; a long list is cut and
    the rest counted. Non-persistent: the check runs again after every start
    (``going_away.py``)."""
    tr_key = "sensors_going_away"
    rows = list(uses)
    shown, more = rows[:GOING_AWAY_MAX_LINES], len(rows[GOING_AWAY_MAX_LINES:])
    placeholders = {
        "version": str(version),
        "uses": "\n".join(f"- {entity_id} ({', '.join(places)})"
                          for entity_id, places in shown),
    }
    if more:
        tr_key = "sensors_going_away_more"
        placeholders["more"] = str(more)
    try:
        ir.async_create_issue(
            hass,
            domain=DOMAIN,
            issue_id="sensors_going_away",
            is_fixable=False,
            is_persistent=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key=tr_key,
            learn_more_url=next_step_url("docs", tr_key, **_versions(hass)),
            translation_placeholders=placeholders,
        )
    except Exception as e:  # noqa: BLE001
        _LOGGER.debug("issue_registry.create sensors_going_away failed: %s", e)


def clear_sensors_going_away(hass: HomeAssistant) -> None:
    """(#1522) Nothing in this home uses a sensor that will go."""
    try:
        ir.async_delete_issue(hass, DOMAIN, "sensors_going_away")
    except Exception as e:  # noqa: BLE001
        _LOGGER.debug("issue_registry.delete sensors_going_away failed: %s", e)


def raise_features_going_away(hass: HomeAssistant, *, version: str, names: list[Any]) -> None:
    """(#1529) Features that are switched on in this home will be removed
    in SEM ``version``. ``names``: each feature by the name SEM shows for
    it. One Repair for all of them. Non-persistent, like the sensors' one."""
    try:
        ir.async_create_issue(
            hass,
            domain=DOMAIN,
            issue_id="features_going_away",
            is_fixable=False,
            is_persistent=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key="features_going_away",
            learn_more_url=next_step_url("docs", "features_going_away", **_versions(hass)),
            translation_placeholders={
                "version": str(version),
                "uses": "\n".join(f"- {name}" for name in names),
            },
        )
    except Exception as e:  # noqa: BLE001
        _LOGGER.debug("issue_registry.create features_going_away failed: %s", e)


def clear_features_going_away(hass: HomeAssistant) -> None:
    """(#1529) No feature that will go is switched on here."""
    try:
        ir.async_delete_issue(hass, DOMAIN, "features_going_away")
    except Exception as e:  # noqa: BLE001
        _LOGGER.debug("issue_registry.delete features_going_away failed: %s", e)


def raise_settings_going_away(hass: HomeAssistant, *, version: str, rows: list[Any]) -> None:
    """(#1528) Settings this home changed by hand will be removed in SEM
    ``version``. ``rows``: ``(key, the value held, the value SEM uses)``.
    One Repair for all of them. Non-persistent, like the sensors' one."""
    try:
        ir.async_create_issue(
            hass,
            domain=DOMAIN,
            issue_id="settings_going_away",
            is_fixable=False,
            is_persistent=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key="settings_going_away",
            learn_more_url=next_step_url("docs", "settings_going_away", **_versions(hass)),
            translation_placeholders={
                "version": str(version),
                "uses": "\n".join(f"- {key}: {held} ({own})" for key, held, own in rows),
            },
        )
    except Exception as e:  # noqa: BLE001
        _LOGGER.debug("issue_registry.create settings_going_away failed: %s", e)


def clear_settings_going_away(hass: HomeAssistant) -> None:
    """(#1528) No setting that will go holds another value than SEM's own."""
    try:
        ir.async_delete_issue(hass, DOMAIN, "settings_going_away")
    except Exception as e:  # noqa: BLE001
        _LOGGER.debug("issue_registry.delete settings_going_away failed: %s", e)


def raise_actions_going_away(hass: HomeAssistant, *, version: str, uses: list[Any]) -> None:
    """(#1529) Actions this home calls will be removed in SEM ``version``.
    ``uses``: ``(action, places)`` rows, ``places`` naming where the action
    is called ("automation", "script", "dashboard"). One Repair for all of
    them. Non-persistent, like the sensors' one."""
    try:
        ir.async_create_issue(
            hass,
            domain=DOMAIN,
            issue_id="actions_going_away",
            is_fixable=False,
            is_persistent=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key="actions_going_away",
            learn_more_url=next_step_url("docs", "actions_going_away", **_versions(hass)),
            translation_placeholders={
                "version": str(version),
                "uses": "\n".join(f"- {action} ({', '.join(places)})"
                                  for action, places in uses),
            },
        )
    except Exception as e:  # noqa: BLE001
        _LOGGER.debug("issue_registry.create actions_going_away failed: %s", e)


def clear_actions_going_away(hass: HomeAssistant) -> None:
    """(#1529) Nothing in this home calls an action that will go."""
    try:
        ir.async_delete_issue(hass, DOMAIN, "actions_going_away")
    except Exception as e:  # noqa: BLE001
        _LOGGER.debug("issue_registry.delete actions_going_away failed: %s", e)


def raise_battery_charge_limit_not_put_back(
        hass: HomeAssistant, *, entity_id: str, target_w: float,
        current_w: Optional[float] = None) -> None:
    """(#1529) Charge pacing is removed and its cap is still on the
    battery's charge limit: SEM could not put the limit back within an hour
    (``retired_charge_cap.py``). Names the entity to set by hand, the value
    SEM tries to set, and the last known value when there is one.
    Non-persistent: after a start the hour runs again."""
    tr_key = "battery_charge_limit_not_put_back"
    placeholders = {"entity": str(entity_id), "target": f"{float(target_w):.0f}"}
    if current_w is None:
        tr_key = "battery_charge_limit_not_put_back_unread"
    else:
        placeholders["current"] = f"{float(current_w):.0f}"
    try:
        ir.async_create_issue(
            hass,
            domain=DOMAIN,
            issue_id="battery_charge_limit_not_put_back",
            is_fixable=False,
            is_persistent=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key=tr_key,
            learn_more_url=next_step_url("docs", tr_key, **_versions(hass)),
            translation_placeholders=placeholders,
        )
    except Exception as e:  # noqa: BLE001
        _LOGGER.debug(
            "issue_registry.create battery_charge_limit_not_put_back failed: %s", e)


def clear_battery_charge_limit_not_put_back(hass: HomeAssistant) -> None:
    """(#1529) The limit is back, or no cap was left."""
    try:
        ir.async_delete_issue(hass, DOMAIN, "battery_charge_limit_not_put_back")
    except Exception as e:  # noqa: BLE001
        _LOGGER.debug(
            "issue_registry.delete battery_charge_limit_not_put_back failed: %s", e)


def raise_no_forecast_integration(hass: HomeAssistant) -> None:
    """File a repair when SEM has been running without a usable
    solar-forecast integration for long enough that the user
    presumably forgot to install one (vs first-boot configuring)."""
    try:
        ir.async_create_issue(
            hass,
            domain=DOMAIN,
            issue_id="no_forecast_integration",
            is_fixable=False,
            is_persistent=True,
            severity=ir.IssueSeverity.WARNING,
            translation_key="no_forecast_integration",
            learn_more_url=next_step_url("docs", "no_forecast_integration", **_versions(hass)),
        )
    except Exception as e:  # noqa: BLE001
        _LOGGER.debug("issue_registry.create no_forecast failed: %s", e)


def clear_no_forecast_integration(hass: HomeAssistant) -> None:
    try:
        ir.async_delete_issue(hass, DOMAIN, "no_forecast_integration")
    except Exception as e:  # noqa: BLE001
        _LOGGER.debug("issue_registry.delete no_forecast failed: %s", e)


def raise_no_recorder(hass: HomeAssistant) -> None:
    """File a repair when the recorder integration is unavailable —
    SEM can't bootstrap EV / forecast history from past states."""
    try:
        ir.async_create_issue(
            hass,
            domain=DOMAIN,
            issue_id="no_recorder",
            is_fixable=False,
            is_persistent=True,
            severity=ir.IssueSeverity.WARNING,
            translation_key="no_recorder",
            learn_more_url=next_step_url("docs", "no_recorder", **_versions(hass)),
        )
    except Exception as e:  # noqa: BLE001
        _LOGGER.debug("issue_registry.create no_recorder failed: %s", e)


def clear_no_recorder(hass: HomeAssistant) -> None:
    try:
        ir.async_delete_issue(hass, DOMAIN, "no_recorder")
    except Exception as e:  # noqa: BLE001
        _LOGGER.debug("issue_registry.delete no_recorder failed: %s", e)


# ---------------------------------------------------------------------------
# Heat pump misconfiguration (#432)
# ---------------------------------------------------------------------------


def _heat_pump_relay_issue_id(slot: str, entity_id: str) -> str:
    """Stable per-relay issue id. ``slot`` is ``"relay1"`` or ``"relay2"``."""
    return f"heat_pump_{slot}_unavailable_{entity_id}"


def raise_heat_pump_relay_unavailable(
    hass: HomeAssistant,
    slot: str,
    entity_id: str,
    *,
    minutes_unavailable: int = 5,
) -> None:
    """File a repair when a configured SG-Ready relay entity
    (``heat_pump_relay1_entity`` / ``heat_pump_relay2_entity``) has been
    ``unavailable`` / ``unknown`` / missing past the threshold.

    Surfaces the case where the user wired up ESP relays / Shelly
    switches and SEM cannot actually toggle them — silent failure pre-
    #432 (the heat pump controller registers happily, then no-ops on
    every command). The user sees one entry per relay in
    Settings → System → Repairs telling them which entity to fix.
    """
    try:
        ir.async_create_issue(
            hass,
            domain=DOMAIN,
            issue_id=_heat_pump_relay_issue_id(slot, entity_id),
            is_fixable=False,
            is_persistent=True,
            severity=ir.IssueSeverity.WARNING,
            translation_key="heat_pump_relay_unavailable",
            learn_more_url=next_step_url("docs", "heat_pump_relay_unavailable", **_versions(hass)),
            translation_placeholders={
                "slot": slot,
                "entity_id": entity_id,
                "minutes": str(minutes_unavailable),
            },
        )
    except Exception as e:  # noqa: BLE001
        _LOGGER.debug(
            "issue_registry.create heat_pump_relay_unavailable failed for %s/%s: %s",
            slot, entity_id, e,
        )


def clear_heat_pump_relay_unavailable(
    hass: HomeAssistant, slot: str, entity_id: str,
) -> None:
    """Clear the relay repair when the entity reports a real state."""
    try:
        ir.async_delete_issue(
            hass, DOMAIN, _heat_pump_relay_issue_id(slot, entity_id),
        )
    except Exception as e:  # noqa: BLE001
        _LOGGER.debug(
            "issue_registry.delete heat_pump_relay_unavailable failed for %s/%s: %s",
            slot, entity_id, e,
        )


# ---------------------------------------------------------------------------
# Hot water misconfiguration (#454)
# ---------------------------------------------------------------------------


def _hot_water_entity_issue_id(entity_id: str) -> str:
    """Stable issue id for the boiler-control entity Repair."""
    return f"hot_water_entity_unavailable_{entity_id}"


def _hot_water_temp_sensor_issue_id(entity_id: str) -> str:
    """Stable issue id for the temperature-sensor Repair."""
    return f"hot_water_temperature_sensor_unavailable_{entity_id}"


def raise_hot_water_entity_unavailable(
    hass: HomeAssistant,
    entity_id: str,
    *,
    minutes_unavailable: int = 5,
) -> None:
    """File a repair when the configured ``hot_water_entity`` (the
    boiler control — switch/water_heater/climate) has been unavailable
    past the threshold.

    Without this, SEM can register the controller fine but every
    surplus-dispatch command no-ops silently — the boiler is never
    actually controlled. Mirrors the heat_pump_relay_unavailable
    pattern (#432)."""
    try:
        ir.async_create_issue(
            hass,
            domain=DOMAIN,
            issue_id=_hot_water_entity_issue_id(entity_id),
            is_fixable=False,
            is_persistent=True,
            severity=ir.IssueSeverity.WARNING,
            translation_key="hot_water_entity_unavailable",
            learn_more_url=next_step_url("docs", "hot_water_entity_unavailable", **_versions(hass)),
            translation_placeholders={
                "entity_id": entity_id,
                "minutes": str(minutes_unavailable),
            },
        )
    except Exception as e:  # noqa: BLE001
        _LOGGER.debug(
            "issue_registry.create hot_water_entity_unavailable failed for %s: %s",
            entity_id, e,
        )


def clear_hot_water_entity_unavailable(
    hass: HomeAssistant, entity_id: str,
) -> None:
    """Clear the boiler-control Repair when the entity recovers."""
    try:
        ir.async_delete_issue(
            hass, DOMAIN, _hot_water_entity_issue_id(entity_id),
        )
    except Exception as e:  # noqa: BLE001
        _LOGGER.debug(
            "issue_registry.delete hot_water_entity_unavailable failed for %s: %s",
            entity_id, e,
        )


def raise_hot_water_temperature_sensor_unavailable(
    hass: HomeAssistant,
    entity_id: str,
    *,
    minutes_unavailable: int = 5,
) -> None:
    """File a repair when the configured ``hot_water_temperature_sensor``
    has been unavailable past the threshold.

    Distinct from the boiler-entity repair because the safety semantics
    differ: a broken temp sensor causes ``is_temperature_safe()`` to
    return False (post-#420 fail-safe), which means SEM stops activating
    the boiler entirely. The user needs to KNOW why the boiler stopped
    responding to surplus — this Repair surfaces it."""
    try:
        ir.async_create_issue(
            hass,
            domain=DOMAIN,
            issue_id=_hot_water_temp_sensor_issue_id(entity_id),
            is_fixable=False,
            is_persistent=True,
            severity=ir.IssueSeverity.WARNING,
            translation_key="hot_water_temperature_sensor_unavailable",
            learn_more_url=next_step_url("docs", "hot_water_temperature_sensor_unavailable", **_versions(hass)),
            translation_placeholders={
                "entity_id": entity_id,
                "minutes": str(minutes_unavailable),
            },
        )
    except Exception as e:  # noqa: BLE001
        _LOGGER.debug(
            "issue_registry.create hot_water_temperature_sensor_unavailable failed for %s: %s",
            entity_id, e,
        )


def clear_hot_water_temperature_sensor_unavailable(
    hass: HomeAssistant, entity_id: str,
) -> None:
    """Clear the temp-sensor Repair when the entity recovers."""
    try:
        ir.async_delete_issue(
            hass, DOMAIN, _hot_water_temp_sensor_issue_id(entity_id),
        )
    except Exception as e:  # noqa: BLE001
        _LOGGER.debug(
            "issue_registry.delete hot_water_temperature_sensor_unavailable failed for %s: %s",
            entity_id, e,
        )


def clear_orphan_hot_water_repairs(
    hass: HomeAssistant,
    *,
    currently_configured_entity: Optional[str],
    currently_configured_temp_sensor: Optional[str],
) -> int:
    """Sweep orphan hot-water repairs whose entity_id is no longer in
    config. Same pattern as ``clear_orphan_heat_pump_relay_repairs``:
    user reconfigures the boiler from ``switch.old`` to ``switch.new``,
    new entity works (no new repair), old repair stuck in the registry.

    Returns the count cleared."""
    try:
        registry = ir.async_get(hass)
    except Exception as e:  # noqa: BLE001
        _LOGGER.debug("issue_registry.async_get failed during orphan sweep: %s", e)
        return 0

    cleared = 0
    keep_entity = {currently_configured_entity} if currently_configured_entity else set()
    keep_temp = {currently_configured_temp_sensor} if currently_configured_temp_sensor else set()
    try:
        candidates: list[str] = []
        for (domain, issue_id) in list(registry.issues.keys()):
            if domain != DOMAIN:
                continue
            if issue_id.startswith("hot_water_entity_unavailable_"):
                eid = issue_id[len("hot_water_entity_unavailable_"):]
                if eid not in keep_entity:
                    candidates.append(issue_id)
            elif issue_id.startswith("hot_water_temperature_sensor_unavailable_"):
                eid = issue_id[len("hot_water_temperature_sensor_unavailable_"):]
                if eid not in keep_temp:
                    candidates.append(issue_id)
            elif (issue_id.startswith("heater_no_rise_")
                  or issue_id.startswith("legionella_below_stop_")
                  or issue_id.startswith("legionella_above_unit_max_")) and not keep_entity:
                # (#1369) no tank left in the settings: nothing to warm
                candidates.append(issue_id)
        for issue_id in candidates:
            try:
                ir.async_delete_issue(hass, DOMAIN, issue_id)
                cleared += 1
                _LOGGER.info(
                    "Cleared orphan hot-water repair: %s "
                    "(entity no longer in SEM config)",
                    issue_id,
                )
            except Exception as e:  # noqa: BLE001
                _LOGGER.debug(
                    "issue_registry.delete failed for orphan %s: %s",
                    issue_id, e,
                )
    except Exception as e:  # noqa: BLE001
        _LOGGER.debug("Orphan hot-water repair sweep failed: %s", e)

    return cleared


def clear_orphan_heat_pump_relay_repairs(
    hass: HomeAssistant,
    *,
    currently_configured_ids: set[str],
) -> int:
    """Sweep the issue registry for ``heat_pump_relayN_unavailable_<entity_id>``
    issues whose ``<entity_id>`` is NOT in the currently-configured set, and
    delete them.

    Fixes the orphan-repair class of bug: user reconfigures from
    ``switch.old_entity_a`` to ``switch.new_entity_b``, the new relays are
    healthy so no new repair fires, but the OLD repair filed against
    ``switch.old_entity_a`` stays in the registry indefinitely because the
    per-cycle clear path only addresses CURRENTLY-configured entities.
    Reported live by RienduPre on #448 (2026-06-08).

    Returns the count of orphan repairs cleared, for log visibility.
    """
    try:
        registry = ir.async_get(hass)
    except Exception as e:  # noqa: BLE001
        _LOGGER.debug("issue_registry.async_get failed during orphan-sweep: %s", e)
        return 0

    cleared = 0
    try:
        # ``registry.issues`` is a dict keyed by ``(domain, issue_id)``.
        # We can't iterate-and-mutate, so collect first.
        candidates: list[str] = []
        for (domain, issue_id) in list(registry.issues.keys()):
            if domain != DOMAIN:
                continue
            # Issue ids: heat_pump_relay1_unavailable_<entity_id>
            #            heat_pump_relay2_unavailable_<entity_id>
            for prefix in ("heat_pump_relay1_unavailable_", "heat_pump_relay2_unavailable_"):
                if issue_id.startswith(prefix):
                    eid = issue_id[len(prefix):]
                    if eid not in currently_configured_ids:
                        candidates.append(issue_id)
                    break
        for issue_id in candidates:
            try:
                ir.async_delete_issue(hass, DOMAIN, issue_id)
                cleared += 1
                _LOGGER.info(
                    "Cleared orphan heat-pump relay repair: %s "
                    "(entity no longer in SEM config)",
                    issue_id,
                )
            except Exception as e:  # noqa: BLE001
                _LOGGER.debug(
                    "issue_registry.delete failed for orphan %s: %s",
                    issue_id, e,
                )
    except Exception as e:  # noqa: BLE001
        _LOGGER.debug("Orphan heat-pump-repair sweep failed: %s", e)

    return cleared


def raise_heat_pump_partial_sg_ready(hass: HomeAssistant) -> None:
    """File a repair when exactly one of the two SG-Ready relays is
    configured AND no climate fallback is set. The SG-Ready protocol
    needs BOTH relays (it encodes the four states as a 2-bit binary).
    A single relay is a config mistake the user almost certainly
    didn't intend.
    """
    try:
        ir.async_create_issue(
            hass,
            domain=DOMAIN,
            issue_id="heat_pump_partial_sg_ready",
            is_fixable=False,
            is_persistent=True,
            severity=ir.IssueSeverity.WARNING,
            translation_key="heat_pump_partial_sg_ready",
            learn_more_url=next_step_url("docs", "heat_pump_partial_sg_ready", **_versions(hass)),
        )
    except Exception as e:  # noqa: BLE001
        _LOGGER.debug(
            "issue_registry.create heat_pump_partial_sg_ready failed: %s", e,
        )


def raise_heat_pump_contact_values_missing(hass: HomeAssistant, *, contact: str,
                                           entity_id: Any, missing: str) -> None:
    """(#801) A SG-Ready contact points at a text/number/select entity but
    one of the two values SEM must write is not set.

    The config flow refuses this, but the dashboard Config card saves every
    field through ``set_option`` one at a time — so the pairing rule cannot
    live only in the form. A contact SEM cannot drive fails EVERY write, and
    without this the only trace is a log line: the user sees a green "saved"
    and a heat pump that never boosts again.
    """
    try:
        ir.async_create_issue(
            hass,
            domain=DOMAIN,
            issue_id=f"heat_pump_contact_values_missing_{contact}",
            is_fixable=False,
            is_persistent=True,
            severity=ir.IssueSeverity.ERROR,
            translation_key="heat_pump_contact_values_missing",
            learn_more_url=next_step_url(
                "docs", "heat_pump_contact_values_missing", **_versions(hass)),
            translation_placeholders={
                "contact": str(contact),
                "entity_id": str(entity_id or "—"),
                "missing": str(missing),
            },
        )
    except Exception as e:  # noqa: BLE001
        _LOGGER.debug(
            "issue_registry.create heat_pump_contact_values_missing failed: %s", e,
        )


def clear_heat_pump_contact_values_missing(hass: HomeAssistant, *, contact: str) -> None:
    try:
        ir.async_delete_issue(
            hass, DOMAIN, f"heat_pump_contact_values_missing_{contact}")
    except Exception as e:  # noqa: BLE001
        _LOGGER.debug(
            "issue_registry.delete heat_pump_contact_values_missing failed: %s", e,
        )


def clear_heat_pump_partial_sg_ready(hass: HomeAssistant) -> None:
    try:
        ir.async_delete_issue(hass, DOMAIN, "heat_pump_partial_sg_ready")
    except Exception as e:  # noqa: BLE001
        _LOGGER.debug(
            "issue_registry.delete heat_pump_partial_sg_ready failed: %s", e,
        )


# ---------------------------------------------------------------------------
# KEBA failsafe enabled (#546)
# ---------------------------------------------------------------------------

# Where the user is sent to fix it (how + why to disable the KEBA failsafe).
def raise_keba_failsafe_active(
    hass: HomeAssistant, *, charger_name: str,
) -> None:
    """File a repair when a KEBA charger's failsafe watchdog is enabled (#546).

    The KEBA failsafe drops the offered current to a fallback (6 A) when the
    controller goes quiet; SEM re-asserts the target every cycle, producing the
    6↔9 A flap a steady-needing car can't charge through. evcc (the reference
    implementation) DISABLES the KEBA failsafe for exactly this reason — and so
    does SEM now (it no longer arms it). But the box keeps its OWN failsafe
    until the user turns it off at the charger, which HA's keba.set_failsafe
    service can't do (it rejects timeout 0). So surface an actionable Repair
    that walks them through it. Cleared the moment the failsafe reads off.
    """
    try:
        ir.async_create_issue(
            hass,
            domain=DOMAIN,
            issue_id="keba_failsafe_active",
            is_fixable=False,
            is_persistent=True,
            severity=ir.IssueSeverity.WARNING,
            translation_key="keba_failsafe_active",
            translation_placeholders={"name": charger_name},
            learn_more_url=next_step_url("docs", "keba_failsafe_active", **_versions(hass)),
        )
    except Exception as e:  # noqa: BLE001 — never fail the cycle over a repair
        _LOGGER.debug("issue_registry.create keba_failsafe_active failed: %s", e)


def clear_keba_failsafe_active(hass: HomeAssistant) -> None:
    """Clear the KEBA-failsafe Repair once the failsafe reads off."""
    try:
        ir.async_delete_issue(hass, DOMAIN, "keba_failsafe_active")
    except Exception as e:  # noqa: BLE001
        _LOGGER.debug("issue_registry.delete keba_failsafe_active failed: %s", e)


def detect_keba_failsafe_state(hass: HomeAssistant) -> Optional[bool]:
    """Best-effort read of the KEBA failsafe state from the keba integration's
    failsafe binary sensor (e.g. ``binary_sensor.keba_p30_failsafe_mode``).

    Returns:
      * True  — failsafe is ON (armed).
      * False — failsafe is OFF.
      * None  — no such sensor, or it's ``unavailable``/``unknown`` (KEBA offline).
                "Can't tell" → the caller HOLDS the current Repair state rather
                than clearing it on a transient outage.

    Scoped to entity ids containing BOTH ``keba`` and ``failsafe`` (M3) so an
    unrelated integration's ``*_failsafe`` binary sensor (UPS, inverter battery
    protection) can't trigger a spurious KEBA Repair.
    """
    try:
        for state in hass.states.async_all("binary_sensor"):
            eid = state.entity_id
            if "keba" in eid and "failsafe" in eid:
                if state.state == "on":
                    return True
                if state.state == "off":
                    return False
                # unavailable/unknown → can't tell; keep looking, else None.
        return None
    except Exception as e:  # noqa: BLE001
        _LOGGER.debug("detect_keba_failsafe_state failed: %s", e)
        return None


def _control_entity_issue_id(device_id: str, entity_id: str) -> str:
    """Stable per-charger, per-entity issue id."""
    return f"charger_control_entity_broken_{device_id}_{entity_id}"


def raise_charger_control_entity_broken(
    hass: HomeAssistant,
    device_id: str,
    *,
    name: str,
    entity_id: str,
    capability: str,
    reason: str,
) -> None:
    """File a repair when a charger's configured CONTROL entity cannot be
    commanded (#824).

    Distinct from ``charger_actuation_failed`` on purpose. That one fires
    after three writes that RAISED — and the case this exists for produces
    no error at all: @onkelfu's template number carried an unsupported
    ``mode: slider``, so HA never loaded it (``restored: true``) and every
    write SEM made landed nowhere, silently, for days. A dead control
    entity makes SEM look like it is working while the car does whatever
    it likes, which is why this is a pre-flight check rather than error
    handling.

    ``reason`` is one of ``wrong_domain`` / ``missing`` / ``unavailable``.
    """
    try:
        ir.async_create_issue(
            hass,
            domain=DOMAIN,
            issue_id=_control_entity_issue_id(device_id, entity_id),
            is_fixable=False,
            is_persistent=True,
            severity=ir.IssueSeverity.ERROR,
            translation_key="charger_control_entity_broken",
            learn_more_url=next_step_url("docs", "charger_control_entity_broken", **_versions(hass)),
            translation_placeholders={
                "name": name,
                "entity_id": entity_id,
                "capability": capability,
                "reason": reason,
            },
        )
    except Exception as e:  # noqa: BLE001 — never fail the cycle over a repair
        _LOGGER.debug("issue_registry.create failed for %s: %s", entity_id, e)


def _battery_write_issue_id(entity_id: str) -> str:
    return f"battery_control_write_not_taken_{entity_id}"


def raise_battery_control_write_not_taken(
    hass: HomeAssistant, *, entity_id: str, wanted: str, seen: str,
    strikes: int,
) -> None:
    """(#915) SEM wrote a battery control and the entity never reflected it
    — three cycles running. A declared key cannot say whether a register
    accepts a write, expires it, or is a global setting the vendor says to
    leave alone; only the first write answers that, and this is where the
    answer surfaces instead of staying a log line."""
    try:
        ir.async_create_issue(
            hass,
            domain=DOMAIN,
            issue_id=_battery_write_issue_id(entity_id),
            is_fixable=False,
            is_persistent=True,
            severity=ir.IssueSeverity.WARNING,
            translation_key="battery_control_write_not_taken",
            learn_more_url=next_step_url(
                "docs", "battery_control_write_not_taken", **_versions(hass)),
            translation_placeholders={
                "entity_id": entity_id,
                "wanted": str(wanted),
                "seen": str(seen),
                "strikes": str(strikes),
            },
        )
    except Exception as e:  # noqa: BLE001
        _LOGGER.debug("issue_registry.create failed for %s: %s", entity_id, e)


def clear_battery_control_write_not_taken(hass: HomeAssistant, entity_id: str) -> None:
    try:
        ir.async_delete_issue(hass, DOMAIN, _battery_write_issue_id(entity_id))
    except Exception as e:  # noqa: BLE001
        _LOGGER.debug("issue_registry.delete failed for %s: %s", entity_id, e)


def _battery_option_issue_id(entity_id: str) -> str:
    return f"battery_option_not_listed_{entity_id}"


def raise_battery_option_not_listed(
    hass: HomeAssistant, entity_id: str, *, wanted: str, options: str,
) -> None:
    """(#1544) SEM needs an option this battery select does not list, so it
    sends nothing: Home Assistant refuses such a write on every try. The
    user picks an option from the list, or another select."""
    try:
        ir.async_create_issue(
            hass, domain=DOMAIN,
            issue_id=_battery_option_issue_id(entity_id),
            is_fixable=False, is_persistent=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key="battery_option_not_listed",
            translation_placeholders={
                "entity_id": entity_id, "wanted": wanted, "options": options},
            learn_more_url=next_step_url(
                "docs", "battery_option_not_listed", **_versions(hass)),
        )
    except Exception as e:  # noqa: BLE001
        _LOGGER.debug("issue_registry.create failed for %s: %s", entity_id, e)


def clear_battery_option_not_listed(hass: HomeAssistant, entity_id: str) -> None:
    try:
        ir.async_delete_issue(hass, DOMAIN, _battery_option_issue_id(entity_id))
    except Exception as e:  # noqa: BLE001
        _LOGGER.debug("issue_registry.delete failed for %s: %s", entity_id, e)


_HOLD_OPTION_ISSUE_ID = "battery_hold_option_wrong"


def raise_battery_hold_option_wrong(hass: HomeAssistant, *, entity_id: str,
                                    option: str) -> None:
    """(#1544) The hold option the user picked orders a discharge or a
    charge: SEM does not hold with it."""
    try:
        ir.async_create_issue(
            hass, domain=DOMAIN, issue_id=_HOLD_OPTION_ISSUE_ID,
            is_fixable=False, is_persistent=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key="battery_hold_option_wrong",
            translation_placeholders={"entity_id": entity_id, "option": option},
            learn_more_url=next_step_url(
                "docs", "battery_hold_option_wrong", **_versions(hass)),
        )
    except Exception as e:  # noqa: BLE001
        _LOGGER.debug("issue_registry.create failed for %s: %s", entity_id, e)


def clear_battery_hold_option_wrong(hass: HomeAssistant) -> None:
    try:
        ir.async_delete_issue(hass, DOMAIN, _HOLD_OPTION_ISSUE_ID)
    except Exception as e:  # noqa: BLE001
        _LOGGER.debug("issue_registry.delete failed: %s", e)


def _battery_limit_issue_id(entity_id: str) -> str:
    return f"battery_limit_not_followed_{entity_id}"


def raise_battery_limit_not_followed(
    hass: HomeAssistant, entity_id: str, *, limit: str, power: str,
) -> None:
    """(#1544) The entity shows SEM's discharge limit and the battery goes on
    discharging clearly above it: probably a setpoint, not a limit."""
    try:
        ir.async_create_issue(
            hass, domain=DOMAIN,
            issue_id=_battery_limit_issue_id(entity_id),
            is_fixable=False, is_persistent=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key="battery_limit_not_followed",
            translation_placeholders={
                "entity_id": entity_id, "limit": limit, "power": power},
            learn_more_url=next_step_url(
                "docs", "battery_limit_not_followed", **_versions(hass)),
        )
    except Exception as e:  # noqa: BLE001
        _LOGGER.debug("issue_registry.create failed for %s: %s", entity_id, e)


def clear_battery_limit_not_followed(hass: HomeAssistant) -> None:
    """Whichever entity it names: the user may have picked another since."""
    try:
        for domain, issue_id in list(ir.async_get(hass).issues):
            if (domain == DOMAIN
                    and issue_id.startswith(_battery_limit_issue_id(""))):
                ir.async_delete_issue(hass, DOMAIN, issue_id)
    except Exception as e:  # noqa: BLE001
        _LOGGER.debug("issue_registry.delete failed: %s", e)


def _charge_select_issue_id(entity_id: str) -> str:
    return f"charge_select_stuck_{entity_id}"


def raise_charge_select_stuck(hass: HomeAssistant, *, entity: str,
                              option: str) -> None:
    """(#1346) SEM started a grid charge through a select and cannot put it
    back: the option the select showed before is no longer listed. Three
    failed stops in a row on one list; the user sets it back by hand."""
    try:
        ir.async_create_issue(
            hass,
            domain=DOMAIN,
            issue_id=_charge_select_issue_id(entity),
            is_fixable=False,
            is_persistent=True,
            severity=ir.IssueSeverity.WARNING,
            translation_key="charge_select_stuck",
            learn_more_url=next_step_url(
                "docs", "charge_select_stuck", **_versions(hass)),
            translation_placeholders={"entity": entity, "option": str(option)},
        )
    except Exception as e:  # noqa: BLE001 — never fail the cycle over a repair
        _LOGGER.debug("issue_registry.create failed for %s: %s", entity, e)


def clear_charge_select_stuck(hass: HomeAssistant, entity_id: str) -> None:
    try:
        ir.async_delete_issue(hass, DOMAIN, _charge_select_issue_id(entity_id))
    except Exception as e:  # noqa: BLE001
        _LOGGER.debug("issue_registry.delete failed for %s: %s", entity_id, e)


def clear_charger_control_entity_broken(
    hass: HomeAssistant, device_id: str, entity_id: str,
) -> None:
    """Clear it the moment the entity becomes commandable again."""
    try:
        ir.async_delete_issue(
            hass, DOMAIN, _control_entity_issue_id(device_id, entity_id))
    except Exception as e:  # noqa: BLE001
        _LOGGER.debug("issue_registry.delete failed for %s: %s", entity_id, e)


#: (#1139) The Repairs SEM files for ONE charger, by the id builder that names
#: it. Only the charger's own checks clear them, and only while that charger
#: and that entity are in the config — so a charger the user removed, or an
#: entity they replaced, left its Repair in Settings forever (@OddmarDam:
#: "entity missing" for a deleted "New charger 1", whose ids HA had renamed
#: under it). ``charger_actuation_failed`` is not here: load devices driven
#: by current file it under their own id, and this sweep knows no load ids —
#: ``clear_orphan_repairs`` sweeps it once the loads are built (#1140).
_CHARGER_ONLY_ISSUE_IDS = (
    _failsafe_issue_id,
    _stop_unenforceable_issue_id,
    _stop_war_stand_down_issue_id,
    _phase_mismatch_issue_id,
    _soc_cap_issue_id,
)


def clear_orphan_charger_repairs(
    hass: HomeAssistant,
    *,
    charger_ids: set[str],
    control_entities: set[tuple[str, str]],
) -> int:
    """(#1139) Delete every per-charger Repair no configured charger owns.

    ``charger_ids`` are the chargers SEM runs now; ``control_entities`` the
    ``(charger id, entity id)`` pairs whose control check runs now. A
    ``charger_control_entity_broken`` Repair outside those pairs, or a
    per-charger Repair of an id outside ``charger_ids``, is deleted. Called
    once per setup, after the chargers are registered: every config change
    reloads SEM, so that is when an owner can disappear.

    Returns the count cleared."""
    keep = {_control_entity_issue_id(str(cid), eid)
            for cid, eid in control_entities}
    prefixes = [_control_entity_issue_id("", "")[:-1]]
    for build in _CHARGER_ONLY_ISSUE_IDS:
        prefixes.append(build(""))
        keep |= {build(str(cid)) for cid in charger_ids}
    try:
        registry = ir.async_get(hass)
        orphans = [issue_id for (domain, issue_id) in list(registry.issues)
                   if domain == DOMAIN and issue_id.startswith(tuple(prefixes))
                   and issue_id not in keep]
    except Exception as e:  # noqa: BLE001 — never fail a setup over a repair
        _LOGGER.debug("Orphan charger-repair sweep failed: %s", e)
        return 0
    cleared = 0
    for issue_id in orphans:
        try:
            ir.async_delete_issue(hass, DOMAIN, issue_id)
            cleared += 1
            _LOGGER.info("Cleared orphan charger repair: %s (charger or "
                         "entity no longer in SEM config)", issue_id)
        except Exception as e:  # noqa: BLE001
            _LOGGER.debug("issue_registry.delete failed for orphan %s: %s",
                          issue_id, e)
    return cleared


#: (#1140) The Repairs keyed on a thing SEM reads, writes or drives, by the
#: kind of owner that names it. Each is cleared only by its own check, and
#: that check runs only for what SEM still uses: change the grid sensor, and
#: the old one's "unavailable" Repair stayed in Settings for good.
#: ``read`` — an entity ``SensorReader._read_sensor`` reads; ``battery`` — a
#: battery entity named in the config; ``device`` — a device SEM drives by
#: current (a charger, or a load under its own id).
_ORPHAN_SWEPT_ISSUE_IDS = {
    "read": (_sensor_issue_id, _stale_issue_id),
    "battery": (
        _battery_write_issue_id,
        _battery_option_issue_id,    # (#1544)
        _battery_limit_issue_id,     # (#1544)
        _charge_select_issue_id,
        _battery_force_discharge_issue_id,
        _operating_mode_issue_id,
        _work_mode_issue_id,
        _hold_charges_issue_id,      # (#1362) the charge select
    ),
    "device": (_actuation_issue_id,),
}


def clear_orphan_repairs(
    hass: HomeAssistant,
    *,
    read_entities: frozenset[str] | None = None,
    battery_entities: set[str] | None = None,
    device_ids: set[str] | None = None,
) -> int:
    """(#1140) Delete the Repairs of a sensor, battery entity or device SEM
    no longer uses.

    Each argument is what one kind of owner uses now — see
    ``_ORPHAN_SWEPT_ISSUE_IDS``. A Repair of that kind filed under anything
    else is deleted. ``None`` means "not known": that kind is left alone.

    Returns the count cleared."""
    keep: set[str] = set()
    prefixes: list[str] = []
    for kind, used in (("read", read_entities), ("battery", battery_entities),
                       ("device", device_ids)):
        if used is None:
            continue
        for build in _ORPHAN_SWEPT_ISSUE_IDS[kind]:
            prefixes.append(build(""))
            keep |= {build(str(x)) for x in used if x}
    if not prefixes:
        return 0
    try:
        registry = ir.async_get(hass)
        orphans = [issue_id for (domain, issue_id) in list(registry.issues)
                   if domain == DOMAIN and issue_id.startswith(tuple(prefixes))
                   and issue_id not in keep]
    except Exception as e:  # noqa: BLE001 — never fail a cycle over a repair
        _LOGGER.debug("Orphan repair sweep failed: %s", e)
        return 0
    cleared = 0
    for issue_id in orphans:
        try:
            ir.async_delete_issue(hass, DOMAIN, issue_id)
            cleared += 1
            _LOGGER.info("Cleared orphan repair: %s (SEM no longer reads, "
                         "writes or drives it)", issue_id)
        except Exception as e:  # noqa: BLE001
            _LOGGER.debug("issue_registry.delete failed for orphan %s: %s",
                          issue_id, e)
    return cleared


_PREVIOUS_INSTALL_ISSUE_ID = "previous_install_leftovers"


def raise_previous_install_leftovers(hass: HomeAssistant, removed: int) -> None:
    """(#935) SEM found and removed files a previous install left behind.

    The stores are SEM's own and go without asking. What this card is for is
    the half SEM must NOT take: the generated dashboard and the long-term
    statistics of the old install's entities are the user's history, and a
    year of solar yield is not SEM's to delete because a config entry was
    re-created. So: say what was cleaned, name what was left, and give the one
    action that clears the rest — ``solar_energy_management.remove_leftovers``.

    Not fixable in place on purpose: the answer is a choice, not a repair, and
    it is reversible only in the direction of keeping.
    """
    try:
        ir.async_create_issue(
            hass,
            domain=DOMAIN,
            issue_id=_PREVIOUS_INSTALL_ISSUE_ID,
            is_fixable=False,
            # Persistent, though the sweep that raises it runs once: the card
            # is about state that OUTLIVES it — the user's statistics are
            # still on disk — and nothing re-raises it, because after the
            # sweep there are no orphans left to find. Non-persistent, the
            # message would vanish at the next restart, quite possibly before
            # anyone read it (seen on the .46 rig, 12.09).
            is_persistent=True,
            severity=ir.IssueSeverity.WARNING,
            translation_key="previous_install_leftovers",
            learn_more_url=next_step_url(
                "docs", "previous_install_leftovers", **_versions(hass)),
            translation_placeholders={"removed": str(removed)},
        )
    except Exception as e:  # noqa: BLE001 — never fail a setup over a repair
        _LOGGER.debug("issue_registry.create failed for leftovers: %s", e)


def clear_previous_install_leftovers(hass: HomeAssistant) -> None:
    """The user answered — by running the service, or by not caring."""
    try:
        ir.async_delete_issue(hass, DOMAIN, _PREVIOUS_INSTALL_ISSUE_ID)
    except Exception as e:  # noqa: BLE001
        _LOGGER.debug("issue_registry.delete failed for leftovers: %s", e)


def _external_write_issue_id(device: str) -> str:
    return f"external_write_seen_{device}"


def raise_external_write_seen(hass: HomeAssistant, device: str, *,
                              name: str) -> None:
    """(#1079) A device set to ``observe`` took writes SEM did not make.
    Non-persistent: SEM looks again after every start."""
    try:
        ir.async_create_issue(
            hass,
            domain=DOMAIN,
            issue_id=_external_write_issue_id(device),
            is_fixable=False,
            is_persistent=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key="external_write_seen",
            learn_more_url=next_step_url("docs", "external_write_seen",
                                         **_versions(hass)),
            translation_placeholders={"name": str(name or device)},
        )
    except Exception as e:  # noqa: BLE001 — never fail the cycle over a repair
        _LOGGER.debug("issue_registry.create (external_write_seen_%s) "
                      "failed: %s", device, e)


def clear_external_write_seen(hass: HomeAssistant, device: str) -> None:
    try:
        ir.async_delete_issue(hass, DOMAIN, _external_write_issue_id(device))
    except Exception as e:  # noqa: BLE001
        _LOGGER.debug("issue_registry.delete (external_write_seen_%s) "
                      "failed: %s", device, e)


def _heater_issue_id(tank_id: str) -> str:
    return f"heater_no_rise_{tank_id}"


def raise_heater_no_rise(hass: HomeAssistant, tank_id: str, *, name: str,
                         minutes: int, temp_c: float) -> None:
    """(#1369) The tank drew power for ``minutes`` and did not warm."""
    try:
        ir.async_create_issue(
            hass, domain=DOMAIN, issue_id=_heater_issue_id(tank_id),
            is_fixable=False, is_persistent=True,
            severity=ir.IssueSeverity.WARNING,
            translation_key="heater_no_rise",
            learn_more_url=next_step_url("docs", "heater_no_rise", **_versions(hass)),
            translation_placeholders={
                "name": name, "minutes": str(minutes), "temp": f"{temp_c:.1f}"},
        )
    except Exception as e:  # noqa: BLE001 — never fail the cycle over a repair
        _LOGGER.debug("issue_registry.create failed for heater %s: %s", tank_id, e)


def clear_heater_no_rise(hass: HomeAssistant, tank_id: str) -> None:
    """(#1369) A later run warmed the tank: the fault is gone."""
    try:
        ir.async_delete_issue(hass, DOMAIN, _heater_issue_id(tank_id))
    except Exception as e:  # noqa: BLE001
        _LOGGER.debug("issue_registry.delete failed for heater %s: %s", tank_id, e)


_SET_POWER_ISSUE = "set_power_exceeded_"


def raise_set_power_exceeded(hass: HomeAssistant, devices: Any) -> None:
    """(#1409) One notice per load whose power sensor held well above the
    power the user set for it. SEM keeps the user's number; this only says
    so. Cleared when the load no longer reports it (the setting was raised:
    the rebuilt device starts clean) or the load is gone. Not persistent: a
    restart drops it until the load holds that level again."""
    want: dict[str, Any] = {}
    try:
        for did, dev in dict(devices or {}).items():
            held = getattr(dev, "held_above_set_power_w", None)
            if isinstance(held, (int, float)) and not isinstance(held, bool) and held > 0:
                want[f"{_SET_POWER_ISSUE}{did}"] = dev
        registry = ir.async_get(hass)
        for (domain, issue_id) in list(registry.issues.keys()):
            if (domain == DOMAIN and issue_id.startswith(_SET_POWER_ISSUE)
                    and issue_id not in want):
                ir.async_delete_issue(hass, DOMAIN, issue_id)
        for issue_id, dev in want.items():
            ir.async_create_issue(
                hass, domain=DOMAIN, issue_id=issue_id,
                is_fixable=False, is_persistent=False,
                severity=ir.IssueSeverity.WARNING,
                translation_key="set_power_exceeded",
                learn_more_url=next_step_url(
                    "docs", "set_power_exceeded", **_versions(hass)),
                translation_placeholders={
                    "name": str(getattr(dev, "name", "") or issue_id),
                    "set_w": str(round(float(getattr(dev, "rated_power", 0) or 0))),
                    "held_w": str(round(float(dev.held_above_set_power_w))),
                },
            )
    except Exception as e:  # noqa: BLE001 — never fail the cycle over a repair
        _LOGGER.debug("set-power repairs failed: %s", e)


def _legionella_stop_issue_id(tank_id: str) -> str:
    return f"legionella_below_stop_{tank_id}"


def raise_legionella_below_stop(hass: HomeAssistant, tank_id: str, *, name: str,
                                stop_c: float, target_c: float) -> None:
    """(#1369) A due Legionella run was skipped: the user's own stop on the
    tank's temperature sits below the Legionella target."""
    try:
        ir.async_create_issue(
            hass, domain=DOMAIN, issue_id=_legionella_stop_issue_id(tank_id),
            is_fixable=False, is_persistent=True,
            severity=ir.IssueSeverity.WARNING,
            translation_key="legionella_below_stop",
            learn_more_url=next_step_url("docs", "legionella_below_stop", **_versions(hass)),
            translation_placeholders={
                "name": name, "stop": f"{stop_c:.0f}", "target": f"{target_c:.0f}"},
        )
    except Exception as e:  # noqa: BLE001 — never fail the cycle over a repair
        _LOGGER.debug("issue_registry.create failed for legionella stop %s: %s", tank_id, e)


def _legionella_max_issue_id(tank_id: str) -> str:
    return f"legionella_above_unit_max_{tank_id}"


def raise_legionella_above_unit_max(hass: HomeAssistant, tank_id: str, *,
                                    name: str, max_c: float,
                                    target_c: float) -> None:
    """(#1396) The tank accepts at most ``max_c``, below the Legionella
    target: SEM heats to the maximum, which may not disinfect the tank."""
    try:
        ir.async_create_issue(
            hass, domain=DOMAIN, issue_id=_legionella_max_issue_id(tank_id),
            is_fixable=False, is_persistent=True,
            severity=ir.IssueSeverity.WARNING,
            translation_key="legionella_above_unit_max",
            learn_more_url=next_step_url("docs", "legionella_above_unit_max", **_versions(hass)),
            translation_placeholders={
                "name": name, "max": f"{max_c:.0f}", "target": f"{target_c:.0f}"},
        )
    except Exception as e:  # noqa: BLE001 — never fail the cycle over a repair
        _LOGGER.debug("issue_registry.create failed for legionella max %s: %s", tank_id, e)


def clear_legionella_above_unit_max(hass: HomeAssistant, tank_id: str) -> None:
    """(#1396) The target fits the tank again (or no maximum is known)."""
    try:
        ir.async_delete_issue(hass, DOMAIN, _legionella_max_issue_id(tank_id))
    except Exception as e:  # noqa: BLE001
        _LOGGER.debug("issue_registry.delete failed for legionella max %s: %s", tank_id, e)


def clear_legionella_below_stop(hass: HomeAssistant, tank_id: str) -> None:
    """(#1369) The stop no longer blocks the run (raised, removed, or the
    target lowered): the repair is gone."""
    try:
        ir.async_delete_issue(hass, DOMAIN, _legionella_stop_issue_id(tank_id))
    except Exception as e:  # noqa: BLE001
        _LOGGER.debug("issue_registry.delete failed for legionella stop %s: %s", tank_id, e)


def _price_number(value: float) -> str:
    """A price as a person types it: 0.36, 0.075, 0.1631."""
    return f"{float(value):.4f}".rstrip("0").rstrip(".")


def raise_price_not_read(hass: HomeAssistant, side: str, *, entity: str) -> None:
    """(#1487) SEM cannot read the ``import`` / ``export`` price it was told
    to read, and counts with a stand-in. Its own price sensor shows no value
    meanwhile, so HA's Energy Dashboard waits. This says why. With no
    ``entity`` (a tariff that follows a sensor, and none was found) the
    text says that instead of naming one."""
    import_key = "import_price_not_read"
    export_key = "export_price_not_read"
    none_key = "import_price_no_sensor"
    key = import_key if side == "import" else export_key
    text_key = none_key if side == "import" and not entity else key
    try:
        ir.async_create_issue(
            hass, domain=DOMAIN, issue_id=key,
            is_fixable=False, is_persistent=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key=text_key,
            learn_more_url=next_step_url("docs", key, **_versions(hass)),
            translation_placeholders=(
                {"entity": str(entity)} if text_key != none_key else None),
        )
    except Exception as e:  # noqa: BLE001 — never fail the cycle over a repair
        _LOGGER.debug("issue_registry.create (%s): %s", key, e)


def clear_price_not_read(hass: HomeAssistant, side: str) -> None:
    try:
        ir.async_delete_issue(hass, DOMAIN, f"{side}_price_not_read")
    except Exception:  # noqa: BLE001
        pass


def raise_dashboard_price_differs(hass: HomeAssistant, side: str, *,
                                  dashboard: float, sem: float,
                                  currency: str) -> None:
    """(#1487) HA's Energy Dashboard and SEM each hold a typed price for the
    ``import`` / ``export`` side, and the two are not the same. Their money
    can never agree until one is corrected."""
    import_key = "energy_dashboard_import_price_differs"
    export_key = "energy_dashboard_export_price_differs"
    key = import_key if side == "import" else export_key
    try:
        ir.async_create_issue(
            hass, domain=DOMAIN, issue_id=key,
            is_fixable=False, is_persistent=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key=key,
            learn_more_url=next_step_url("docs", key, **_versions(hass)),
            translation_placeholders={
                "dashboard": _price_number(dashboard), "sem": _price_number(sem),
                "currency": str(currency or "")},
        )
    except Exception as e:  # noqa: BLE001 — never fail the cycle over a repair
        _LOGGER.debug("issue_registry.create (%s): %s", key, e)


def clear_dashboard_price_differs(hass: HomeAssistant, side: str) -> None:
    try:
        ir.async_delete_issue(hass, DOMAIN, f"energy_dashboard_{side}_price_differs")
    except Exception:  # noqa: BLE001
        pass


def _shared_meter_issue_id(meter: str) -> str:
    return "shared_meter_two_prices_" + "".join(
        ch if ch.isalnum() else "_" for ch in str(meter).lower())


def raise_shared_meter_two_prices(hass: HomeAssistant, meter: str, *,
                                  devices: str, used: str) -> None:
    """(#1417) Devices that share one own meter carry different prices. One
    meter has one price: SEM uses the first device's for all of them."""
    try:
        ir.async_create_issue(
            hass, domain=DOMAIN, issue_id=_shared_meter_issue_id(meter),
            is_fixable=False, is_persistent=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key="shared_meter_two_prices",
            learn_more_url=next_step_url("docs", "shared_meter_two_prices", **_versions(hass)),
            translation_placeholders={"meter": str(meter), "devices": devices,
                                      "used": used},
        )
    except Exception as e:  # noqa: BLE001 — never fail the cycle over a repair
        _LOGGER.debug("issue_registry.create (shared_meter_two_prices): %s", e)


def clear_shared_meter_two_prices(hass: HomeAssistant, meter: str) -> None:
    try:
        ir.async_delete_issue(hass, DOMAIN, _shared_meter_issue_id(meter))
    except Exception:  # noqa: BLE001
        pass
