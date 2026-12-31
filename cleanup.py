"""#935 — what SEM leaves behind, in ONE place.

Removing SEM today deletes a config entry and releases the loads it started.
Everything else it created stays: the per-entry stores, the version marker,
its Repairs, the Lovelace resources pointing at files that are about to
vanish, and — when SEM parked a wallbox — a charger holding "no" with nothing
left on the system to say "yes". @markusschloesser's Spook run on #908 found
119 leftover statistics; the statistics turned out to be the smallest part.

Three rules, from the issue:

* **Hand the hardware back** — and only what SEM itself commanded. That is
  #908's rule (loads), extended by #936 (batteries) and #949 (the charge
  pacer). The charger is the last one.
* **Take its own files** — this entry's stores, its version marker, its
  Repairs, its Lovelace resources. Orphans of older entry ids are swept on
  the next setup and reported, never silently.
* **Offer what is the user's** — the generated dashboard and the long-term
  statistics belong to them. Those are deleted only on an explicit choice.

This module is the INVENTORY and the mechanics; the lifecycle hooks in
``__init__.py`` decide when to call them. Nothing here raises: a teardown
that fails half way must still let HA remove the entry.
"""
from __future__ import annotations

import logging
import os
import re
from typing import Iterable, List, Optional, Sequence, Any, TYPE_CHECKING, cast

from .const import DOMAIN

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

_LOGGER = logging.getLogger(__name__)

#: Per-entry stores, by the key each owner builds. Kept as format strings so
#: the inventory reads like the code that creates them:
#:   coordinator/storage.py  -> f"{DOMAIN}_{entry_id}_energy" / "_daily"
#:   __init__.py             -> f"sem_seen_version_{entry_id}"
#:   coordinator/retired_charge_cap.py (#949, #1529) -> f"sem.pacing.{entry_id}"
#:     (charge pacing is removed; an install may still hold its record)
#:   coordinator/coordinator.py (#955) -> f"sem.export_guard.{entry_id}"
#:   coordinator/coordinator.py (#1180) -> f"sem.charge_target.{entry_id}"
#:   coordinator/coordinator.py (#1181) -> f"sem.forced_charge.{entry_id}"
#:   coordinator/coordinator.py (#1362) -> f"sem.battery_hold.{entry_id}"
_PER_ENTRY_STORE_FORMATS: tuple[str, ...] = (
    f"{DOMAIN}_{{entry_id}}_energy",
    f"{DOMAIN}_{{entry_id}}_daily",
    "sem_seen_version_{entry_id}",
    "sem.pacing.{entry_id}",
    "sem.export_guard.{entry_id}",
    # (#935 follow-up) The park debt — __init__.py:_parked_store. It was
    # missing from its OWN issue's inventory: #935 created this store to let
    # a park outlive the process that took it, and then removal took every
    # file except this one. "Outlive the process" is not "outlive removal" —
    # on removal the box is handed back first, so the debt is paid and the
    # record of it is a leftover. Found by enumerating the Store() calls
    # rather than re-reading the list, which is why the guard below exists.
    "sem.parked.{entry_id}",
    # (#1180) coordinator/coordinator.py — the charge target SEM found
    "sem.charge_target.{entry_id}",
    # (#1181) coordinator/coordinator.py — the forced charges SEM started
    "sem.forced_charge.{entry_id}",
    # (#1362) coordinator/coordinator.py — the selects SEM turned to a hold
    "sem.battery_hold.{entry_id}",
)

#: Per-entry stores whose key carries a SECOND scope (a battery id), so they
#: are matched by prefix rather than built by name.
#:   coordinator/battery_adapters/deye_snapshot_store.py
_PER_ENTRY_STORE_PREFIXES: tuple[str, ...] = (
    "sem.deye.snapshot.{entry_id}.",
    "sem.deye.unsafe.{entry_id}.",
)

#: Stores SEM keeps ONCE for the whole installation, not per entry. They are
#: removed only when the LAST SEM entry goes — a second entry still needs its
#: device mappings and its load priorities.
_INSTALL_WIDE_STORES: tuple[str, ...] = (
    "sem_device_mappings",
    f"{DOMAIN}_device_marks",     # (#1253) features/device_registry.py
    f"{DOMAIN}_load_management_devices",
)

#: Names SEM used before the per-entry scheme and no longer writes. They are
#: pure leftovers on any install old enough to have them (both are live on
#: PROD today), so they go with the last entry like the install-wide ones.
_LEGACY_STORES: tuple[str, ...] = (
    f"{DOMAIN}_daily_storage",
    f"{DOMAIN}_energy_totals",
)


def per_entry_store_keys(entry_id: str) -> List[str]:
    """Every store key that belongs to exactly this config entry."""
    entry_id = str(entry_id or "")
    if not entry_id:
        # A degenerate id would match the prefix of every entry's stores.
        return []
    return [fmt.format(entry_id=entry_id) for fmt in _PER_ENTRY_STORE_FORMATS]


def per_entry_store_prefixes(entry_id: str) -> List[str]:
    """Key prefixes whose matches belong to this entry (Deye, per battery)."""
    entry_id = str(entry_id or "")
    if not entry_id:
        return []
    return [fmt.format(entry_id=entry_id) for fmt in _PER_ENTRY_STORE_PREFIXES]


def install_wide_store_keys() -> List[str]:
    """Stores shared by every SEM entry, plus the retired names."""
    return [*_INSTALL_WIDE_STORES, *_LEGACY_STORES]


def _storage_dir(hass: HomeAssistant) -> Optional[str]:
    try:
        return os.path.join(hass.config.config_dir, ".storage")
    except Exception:  # noqa: BLE001 — a stand-in hass in tests
        return None


def sem_store_names(names: Iterable[str]) -> List[str]:
    """The SEM-looking store keys out of a raw directory listing.

    Pure, so the sweep's judgement can be tested without a filesystem — and
    so the one call that touches the disk has a single home (below).
    """
    return sorted(
        n for n in names
        if (n.startswith((f"{DOMAIN}_", "sem_", "sem.")) and not n.endswith("."))
        and not n.endswith(".bak")
        and ".bak." not in n
    )


def _listdir(path: str) -> List[str]:
    try:
        return os.listdir(path)
    except OSError:
        return []


async def async_existing_store_files(hass: HomeAssistant) -> List[str]:
    """The SEM store keys actually present on disk.

    Reading the directory rather than trusting the inventory is deliberate:
    the point of the orphan sweep is to find files whose owner no longer
    exists, and an owner that no longer exists cannot name its own key.

    Off the event loop — a config directory on a slow SD card is exactly the
    kind of listing HA's blocking-call guard exists to catch.
    """
    path = _storage_dir(hass)
    if not path:
        return []
    names = await hass.async_add_executor_job(_listdir, path)
    return sem_store_names(names)


def orphan_store_keys(names: Iterable[str],
                      live_entry_ids: Iterable[str]) -> List[str]:
    """Which of ``names`` no live config entry owns.

    An install that has been removed and re-added carries the previous entry
    id's pair for ever — seven of them on the .46 rig, ninety-six version
    markers. They are dead weight, and worse, they make "is this a fresh
    install?" unanswerable.

    Install-wide and legacy stores are NOT orphans while any entry lives:
    they have no entry id in their name and are still in use.
    """
    live = {str(e) for e in live_entry_ids if e}
    keep_whole = set(install_wide_store_keys())
    owned: set[str] = set()
    prefixes: List[str] = []
    for entry_id in live:
        owned.update(per_entry_store_keys(entry_id))
        prefixes.extend(per_entry_store_prefixes(entry_id))
    out = []
    for name in sem_store_names(names):
        if name in keep_whole or name in owned:
            continue
        if any(name.startswith(p) for p in prefixes):
            continue
        # Only files that CARRY an entry-scoped shape can be orphans. A SEM
        # store nobody has taught this module about is left alone and named
        # in the report — deleting an unrecognised file is how a cleanup
        # becomes the problem it was written to solve.
        if _looks_entry_scoped(name):
            out.append(name)
    return out


#: What a Home Assistant config-entry id looks like: a 26-character ULID
#: (``01M2BQ1A7MWSNS021PMT5XQMQA``), or the 32-hex-character ids older
#: installs still carry.
_ENTRY_ID_RE = re.compile(r"^(?:[0-9A-Z]{26}|[0-9a-f]{32})$")


def _is_entry_id(text: str) -> bool:
    return bool(_ENTRY_ID_RE.match(text or ""))


def _looks_entry_scoped(name: str) -> bool:
    """True when the key carries a real config-entry id in one of SEM's shapes.

    The id must LOOK like one. The first cut accepted any middle segment, and
    a fault-injection run on the .46 rig (13.09) deleted a file a user had
    copied aside by hand as ``solar_energy_management_mybackup_energy`` — it
    read as an orphaned install's store. A sweep that deletes someone's own
    file is the exact problem this module exists to avoid, so the shape is
    checked rather than assumed: anything else is unrecognised, and
    unrecognised is left alone and named in the log.
    """
    for prefix in ("sem.pacing.", "sem.deye.snapshot.", "sem.deye.unsafe."):
        if name.startswith(prefix):
            # deye keys carry a second scope (the battery id) after the entry
            return _is_entry_id(name[len(prefix):].split(".", 1)[0])
    if name.startswith("sem_seen_version_"):
        return _is_entry_id(name[len("sem_seen_version_"):])
    if name.startswith(f"{DOMAIN}_") and name.endswith(("_energy", "_daily")):
        return _is_entry_id(name[len(DOMAIN) + 1:].rsplit("_", 1)[0])
    return False


async def async_delete_stores(hass: HomeAssistant, keys: Sequence[str]) -> List[str]:
    """Remove each store by key. Returns the keys actually removed."""
    from homeassistant.helpers.storage import Store

    removed: List[str] = []
    for key in keys:
        try:
            await Store(hass, 1, key).async_remove()
            removed.append(key)
        except Exception:  # noqa: BLE001 — one bad file never stops the rest
            _LOGGER.debug("SEM cleanup: could not remove store %s", key,
                          exc_info=True)
    return removed


async def async_entry_stores_removed(hass: HomeAssistant, entry_id: str) -> List[str]:
    """Delete everything this entry owns, including its prefix-scoped stores."""
    keys = list(per_entry_store_keys(entry_id))
    prefixes = per_entry_store_prefixes(entry_id)
    if prefixes:
        on_disk = await async_existing_store_files(hass)
        keys.extend(
            n for n in on_disk
            if any(n.startswith(p) for p in prefixes)
        )
    return await async_delete_stores(hass, keys)


def delete_repairs(hass: HomeAssistant) -> int:
    """Delete every Repair issue SEM raised. Returns how many.

    SEM's issues are all created under its own domain, so the domain IS the
    inventory — no list to keep in step with ``repair_issues.py``, which has
    a dozen issue-id builders and grows.
    """
    try:
        from homeassistant.helpers import issue_registry as ir

        registry = ir.async_get(hass)
        mine = [
            key[1] for key in list(getattr(registry, "issues", {}))
            if isinstance(key, tuple) and len(key) == 2 and key[0] == DOMAIN
        ]
        for issue_id in mine:
            ir.async_delete_issue(hass, DOMAIN, issue_id)
        return len(mine)
    except Exception:  # noqa: BLE001
        _LOGGER.debug("SEM cleanup: could not clear repairs", exc_info=True)
        return 0


#: (#1428) Every persistent notification SEM can raise. A test reads the
#: source for ``notification_id="sem_…"`` and fails if one is missing here.
SEM_NOTIFICATION_IDS = (
    "sem_backfill_battery_nights",
    "sem_dashboard_success",
    "sem_energy_plan_actuation_v18",
    "sem_first_install_welcome",
    "sem_load_shed",
    "sem_phase_shed",
)


def dismiss_notifications(hass: HomeAssistant) -> int:
    """(#1428) Dismiss SEM's persistent notifications. Returns how many ids."""
    try:
        from homeassistant.components import persistent_notification
        for nid in SEM_NOTIFICATION_IDS:
            persistent_notification.async_dismiss(hass, nid)
        return len(SEM_NOTIFICATION_IDS)
    except Exception:  # noqa: BLE001
        _LOGGER.debug("SEM cleanup: could not dismiss notifications", exc_info=True)
        return 0


def delete_own_labels(hass: HomeAssistant, sem_entry_ids: Iterable[str]) -> int:
    """(#1428) Delete the labels SEM made, when the last SEM entry goes.

    SEM creates its labels in HA's label list (#670); uninstall left them
    there. A label is deleted only while it is as SEM made it (its name is
    its id, SEM's description, no colour, no icon) and nothing but SEM's own
    entities carries it, and no automation or script targets it: one you
    changed or use is yours and stays. Never raises; returns how many went.
    """
    try:
        from homeassistant.helpers import area_registry as ar
        from homeassistant.helpers import device_registry as dr
        from homeassistant.helpers import entity_registry as er
        from homeassistant.helpers import label_registry as lr

        from .consts.labels import SEM_LABELS
        labels, ents = lr.async_get(hass), er.async_get(hass)
        devs, areas = dr.async_get(hass), ar.async_get(hass)
    except Exception:  # noqa: BLE001 — a removal must always complete
        _LOGGER.debug("SEM cleanup: label registry unavailable", exc_info=True)
        return 0
    ours = set(sem_entry_ids)
    removed = 0
    for label_id, text in SEM_LABELS.items():
        try:
            lab = labels.async_get_label(label_id)
            if (lab is None or lab.name != label_id or lab.color or lab.icon
                    or (lab.description or "") != text):
                continue
            if any(e.platform != DOMAIN or e.config_entry_id not in ours
                   for e in er.async_entries_for_label(ents, label_id)):
                continue
            if (dr.async_entries_for_label(devs, label_id)
                    or ar.async_entries_for_label(areas, label_id)
                    or _targeted_by_yours(hass, label_id)):
                continue
            labels.async_delete(label_id)
            removed += 1
        except Exception:  # noqa: BLE001
            _LOGGER.debug("SEM cleanup: label %s kept", label_id, exc_info=True)
    return removed


def _targeted_by_yours(hass: HomeAssistant, label_id: str) -> bool:
    """(#1428) An automation or script that targets the label. Unknown (the
    component not loaded or the call failing) counts as yes: keep it."""
    for module, fn in (("automation", "automations_with_label"),
                       ("script", "scripts_with_label")):
        if module not in hass.config.components:
            continue
        try:
            import importlib
            comp = importlib.import_module(f"homeassistant.components.{module}")
            if getattr(comp, fn)(hass, label_id):
                return True
        except Exception:  # noqa: BLE001
            return True
    return False


def _is_sem_resource(url: str) -> bool:
    """A Lovelace resource URL SEM registered.

    Matched on SEM's own path, not on the file name: a user who hand-added a
    resource of their own that happens to be called ``sem-cards.js`` from
    somewhere else keeps it.
    """
    url = str(url or "")
    return f"/{DOMAIN}/dashboard/card/" in url or url.startswith(
        f"/local/{DOMAIN}/")


async def async_deregister_resources(hass: HomeAssistant) -> List[str]:
    """Drop SEM's Lovelace resource rows. Returns the URLs removed.

    Registration happens on every setup and nothing ever undid it, so after a
    removal every dashboard load fetched a module that is gone — a console
    error on a system that no longer has SEM installed to explain it.
    """
    from homeassistant.helpers.storage import Store

    try:
        store: Store[dict[str, Any]]
        store = Store(hass, 1, "lovelace_resources")
        data = await store.async_load() or {}
        items = list(data.get("items") or [])
        keep = [i for i in items if not _is_sem_resource(i.get("url"))]
        dropped = [str(i.get("url")) for i in items if _is_sem_resource(i.get("url"))]
        if dropped:
            data["items"] = keep
            await store.async_save(data)
        return dropped
    except Exception:  # noqa: BLE001
        _LOGGER.debug("SEM cleanup: could not deregister resources",
                      exc_info=True)
        return []


def sem_statistic_ids(hass: HomeAssistant, entry_id: Optional[str] = None) -> List[str]:
    """The long-term statistic ids that belong to SEM's own entities.

    Read from the entity registry, so it is this install's actual entities
    and not a guess from a name pattern.

    Scoped to ONE config entry when given one. Filtering on the platform
    alone was right for the common single-entry install and wrong for the
    only case that matters here: with two SEM entries, clearing "the
    leftovers" before removing the first would have taken the whole history
    of the second, which has no leftover problem and was never mentioned in
    the call (#935 review). An entry that owns no entities returns nothing,
    which is the honest answer and clears nothing.
    """
    try:
        from homeassistant.helpers import entity_registry as er

        return sorted(
            e.entity_id for e in er.async_get(hass).entities.values()
            if e.platform == DOMAIN
            and (entry_id is None or e.config_entry_id == entry_id)
        )
    except Exception:  # noqa: BLE001
        return []


async def async_clear_statistics(hass: HomeAssistant, statistic_ids: Sequence[str]) -> int:
    """Clear SEM's long-term statistics — ONLY ever on an explicit choice.

    Home Assistant keeps statistics after an entity is removed on purpose:
    they are the user's history, and a year of solar yield is not SEM's to
    throw away because SEM is being uninstalled. So this is never part of the
    automatic teardown; it is behind the ``remove_leftovers`` service.

    Through the recorder's own API, not a service call. The first cut called
    ``recorder.clear_statistics``, which does not exist — the recorder
    publishes purge / purge_entities / enable / disable / get_statistics and
    clears statistics over its WEBSOCKET api. So every call failed, warned
    "recorder may be disabled" about a recorder that was loaded and running,
    and reported nothing cleared. Live on the .46 rig, 13.09.
    """
    ids = [s for s in statistic_ids if s]
    if not ids:
        return 0
    try:
        from homeassistant.components.recorder import get_instance

        instance = get_instance(hass)
    except Exception:  # noqa: BLE001 — recorder genuinely absent
        _LOGGER.warning(
            "SEM cleanup: the recorder is not loaded — %d statistic id(s) "
            "left untouched", len(ids))
        return 0
    try:
        # Queued on the recorder's own thread; the call returns once the task
        # is accepted, which is why the count is what was HANDED OVER.
        instance.async_clear_statistics(ids)
    except Exception as e:  # noqa: BLE001
        _LOGGER.warning("SEM cleanup: the recorder refused the clear: %s", e)
        return 0
    return len(ids)


#: The dashboard SEM generates, and its sidebar entry. Both are the USER's
#: once created — they may have edited it — so nothing here runs without an
#: explicit ``remove_leftovers`` call.
_DASHBOARD_PATH = "sem-dashboard"
_DASHBOARD_STORE = f"lovelace.{_DASHBOARD_PATH}"
#: (#1428) Every dashboard SEM ever generated: the retired classic one and
#: the current one (#1321). remove_leftovers takes all of them, plus the
#: copy of the classic dashboard the #1321 migration kept.
SEM_DASHBOARD_PATHS = ("sem-dashboard", "sem-next")
CLASSIC_DASHBOARD_COPY = f"{DOMAIN}.classic_dashboard_copy"


async def async_remove_dashboards(hass: HomeAssistant) -> list[Any]:
    """(#1428) Remove every SEM dashboard and the classic copy. Explicit only."""
    removed = [p for p in SEM_DASHBOARD_PATHS if await async_remove_dashboard(hass, p)]
    if await async_delete_stores(hass, [CLASSIC_DASHBOARD_COPY]):
        removed.append(CLASSIC_DASHBOARD_COPY)
    return removed


def running_dashboards_collection(hass: HomeAssistant) -> Any | None:
    """HA's own dashboards collection, when Lovelace is loaded, else None.

    Lovelace keeps the collection to itself; the only public handle is the
    websocket command it registered (its handler wraps a bound method of the
    object that owns it). Writing through it keeps HA's list, the sidebar and
    the stored view config in step, so HA never writes an old list back.
    """
    try:
        entry = (getattr(hass, "data", None) or {}).get("websocket_api", {}).get("lovelace/dashboards/delete")
        stack = [entry[0] if isinstance(entry, tuple) else entry]
        for _ in range(16):
            if not stack:
                return None
            fn = stack.pop()
            owner = getattr(fn, "__self__", None)
            found = getattr(owner, "storage_collection", None)
            if found is not None and hasattr(found, "async_delete_item"):
                return found
            wrapped = getattr(fn, "__wrapped__", None)
            if wrapped is not None:
                stack.append(wrapped)
            for cell in getattr(fn, "__closure__", None) or ():
                try:
                    inner = cell.cell_contents
                except ValueError:
                    continue
                if callable(inner):
                    stack.append(inner)
    except Exception:  # noqa: BLE001
        _LOGGER.debug("SEM cleanup: no running dashboards collection", exc_info=True)
    return None


async def async_dashboard_item(hass: HomeAssistant, url_path: str) -> dict[str, Any] | None:
    """The dashboard row for ``url_path``, looked up by its URL, never by an
    assumed id (a dashboard made in the UI has a slug id of its own)."""
    from homeassistant.helpers.storage import Store

    collection = running_dashboards_collection(hass)
    items = list(collection.async_items()) if collection is not None else None
    if items is None:
        data: dict[str, Any]
        data = await cast("Store[dict[str, Any]]", Store(hass, 1, "lovelace_dashboards")).async_load() or {}
        items = list(data.get("items") or [])
    return next((dict(i) for i in items if i.get("url_path") == url_path), None)


async def async_remove_dashboard(hass: HomeAssistant, path: str = _DASHBOARD_PATH) -> bool:
    """Delete the generated dashboard and its sidebar entry. Explicit only.

    Returns True when something was removed. Through HA's running collection
    when Lovelace is loaded (list, sidebar and view config go together, and HA
    keeps no stale copy). Otherwise the two stored halves — the view config
    ``lovelace.<id>`` and the row in ``lovelace_dashboards`` — go together or
    not at all, found by ``url_path``.
    """
    from homeassistant.helpers.storage import Store

    item = await async_dashboard_item(hass, path)
    if item is None:
        return False
    collection = running_dashboards_collection(hass)
    if collection is not None:
        try:
            await collection.async_delete_item(item["id"])
            return True
        except Exception:  # noqa: BLE001
            _LOGGER.debug("SEM cleanup: the running collection refused, using the files", exc_info=True)
    removed = False
    try:
        await Store(hass, 1, f"lovelace.{item['id']}").async_remove()
        removed = True
    except Exception:  # noqa: BLE001
        _LOGGER.debug("SEM cleanup: no dashboard store to remove", exc_info=True)
    try:
        store: Store[dict[str, Any]]
        store = Store(hass, 1, "lovelace_dashboards")
        data = await store.async_load() or {}
        items = list(data.get("items") or [])
        keep = [i for i in items if i.get("url_path") != path]
        if len(keep) != len(items):
            data["items"] = keep
            await store.async_save(data)
            removed = True
    except Exception:  # noqa: BLE001
        _LOGGER.debug("SEM cleanup: could not drop the sidebar entry", exc_info=True)
    return removed
