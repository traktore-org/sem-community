"""The option a select LISTS, for a string SEM was given (#1039).

Home Assistant's ``select.select_option`` takes an option exactly as the
entity lists it in its ``options`` attribute. What a person sees in the UI is
something else: the option's LABEL, translated through the integration's
``translation_key``. Ohme lists ``max_charge`` and shows "Max charge"; GoodWe
lists ``eco_charge`` and shows "Eco charge mode". A label written as an
option is refused by HA before it reaches the device, so the charger never
changed mode while SEM believed it had.

Every select write SEM makes goes through :func:`listed_option`:

1. a value the select lists is written as it is;
2. otherwise the ONE listed option whose label (the user's language, then
   English), whose own spelling, or whose device code (#1610: a charger
   that takes ``2`` for the option ``charge``, ``consts/select_codes.py``)
   is the same words as the value;
3. otherwise the value is returned unchanged — HA refuses it with its own
   error, which names the options. SEM never guesses between two candidates.

"The same words" ignores case and treats a space, ``_`` or ``-`` BETWEEN two
letters or digits as one separator — nothing else. A sign or a symbol is
meaning: ``-5`` is not ``5``, ``Offset -1`` is not ``Offset 1`` and
``Solar+`` is not ``Solar``.

``tests/test_1039_listed_option.py`` holds every select write in the package
to this rule.
"""
from __future__ import annotations

import logging
import re
from typing import Any, Dict, Iterable, List, Optional

from .log_gate import log_on_change

_LOGGER = logging.getLogger(__name__)

# A ``-`` right before a digit is a sign or a range, never a separator.
_SEPARATOR = re.compile(r"(?<=[^\W_])(?![\s_-]*-[\s_]*\d)[\s_-]+(?=[^\W_])")


def _words(text: Any) -> str:
    """``"Max charge"``, ``"max_charge"`` and ``"MAX-CHARGE"`` are one key."""
    return _SEPARATOR.sub("_", str(text).strip().casefold())


def pick_listed(options: Iterable[Any], wanted: str,
                labels: Optional[Dict[str, List[str]]] = None) -> str:
    """The option in ``options`` that ``wanted`` names — see the module doc.
    ``labels`` maps an option to the labels HA shows for it."""
    listed = [str(o) for o in options]
    if wanted in listed:
        return wanted
    key = _words(wanted)
    if not key:
        return wanted
    hits = [o for o in listed
            if _words(o) == key
            or any(_words(label) == key for label in (labels or {}).get(o, ()))]
    return hits[0] if len(hits) == 1 else wanted


def _labels(hass: Any, entity_id: str, options: List[str]) -> Dict[str, List[str]]:
    """Option → the labels HA shows for it, from HA's own translation cache.

    A probe: any failure (no registry entry, no ``translation_key``, a test
    double) is "no labels", never an error."""
    try:
        from homeassistant.helpers import entity_registry as er
        from homeassistant.helpers.translation import (
            async_get_cached_translations,
        )
        entry = er.async_get(hass).async_get(entity_id)
        platform = getattr(entry, "platform", None)
        key = getattr(entry, "translation_key", None)
        if not isinstance(platform, str) or not isinstance(key, str):
            return {}
        domain = entity_id.split(".", 1)[0]
        languages = [getattr(hass.config, "language", None), "en"]
        out: Dict[str, List[str]] = {}
        for lang in dict.fromkeys(x for x in languages if isinstance(x, str)):
            table = async_get_cached_translations(hass, lang, "entity", platform)
            for option in options:
                label = table.get(
                    f"component.{platform}.entity.{domain}.{key}.state.{option}")
                if isinstance(label, str) and label:
                    out.setdefault(option, []).append(label)
        return out
    except Exception:  # noqa: BLE001 — a probe, never fatal
        return {}


def option_codes(platform: Any, keys: Iterable[Any],
                 options: Iterable[Any]) -> Dict[str, List[str]]:
    """(#1610) Option → the names the table gives it — its device code and
    every spelling the integration used — for an entity of ``platform``
    whose translation key or unique id carries ``keys``. So a saved number
    and a spelling saved before the integration renamed its options both
    reach the option listed now.

    Only options the select lists, and only when the keys name ONE entry
    of ``consts/select_codes.py``; anything else is "no codes"."""
    from ..consts.select_codes import SELECT_CODES
    table = SELECT_CODES.get(str(platform or ""))
    if not table:
        return {}
    found = {str(k).casefold() for k in keys if isinstance(k, str)} & set(table)
    if len(found) != 1:
        return {}
    listed = [str(o) for o in options]
    out: Dict[str, List[str]] = {}
    for code, spellings in table[found.pop()].items():
        hits = [o for o in listed if o in spellings]
        if len(hits) == 1:
            out.setdefault(hits[0], []).extend((code, *spellings))
    return out


def entry_keys(entry: Any) -> List[str]:
    """(#1610) The words of an entity's translation key and unique id
    (``frc`` and ``293734-select-frc-frc``). Never the entity id:
    a person may rename it."""
    out: List[str] = []
    for raw in (getattr(entry, "translation_key", None),
                getattr(entry, "unique_id", None)):
        if isinstance(raw, str) and raw:
            out.append(raw.casefold())
            out.extend(w for w in re.split(r"[-_.]", raw.casefold()) if w)
    return out


def _codes(hass: Any, entity_id: str, options: List[str]) -> Dict[str, List[str]]:
    """(#1610) :func:`option_codes` for ``entity_id``, by its registry entry.

    A probe like :func:`_labels`: any failure is "no codes"."""
    try:
        from homeassistant.helpers import entity_registry as er
        entry = er.async_get(hass).async_get(entity_id)
        if entry is None:
            return {}
        return option_codes(getattr(entry, "platform", None),
                            entry_keys(entry), options)
    except Exception:  # noqa: BLE001 — a probe, never fatal
        return {}


def hand_back_code(hass: Any, entity_id: Any) -> Optional[str]:
    """(#1610) The code a charger's select is handed back on, when
    ``consts/select_codes.HAND_BACK_CODES`` names one for this entity by its
    registry entry (platform, then exactly one key); else None and the
    caller keeps its own option. A probe: any failure is None."""
    if not entity_id:
        return None
    try:
        from homeassistant.helpers import entity_registry as er
        from ..consts.select_codes import HAND_BACK_CODES
        entry = er.async_get(hass).async_get(str(entity_id))
        table = HAND_BACK_CODES.get(str(getattr(entry, "platform", "") or ""))
        if entry is None or not table:
            return None
        found = set(entry_keys(entry)) & set(table)
        return table[found.pop()] if len(found) == 1 else None
    except Exception:  # noqa: BLE001 — a probe, never fatal
        return None


def listed_option(hass: Any, entity_id: Any, wanted: Any) -> Any:
    """The option ``entity_id`` lists for ``wanted`` — see the module doc."""
    if not isinstance(wanted, str) or not wanted or not entity_id:
        return wanted
    try:
        state = hass.states.get(entity_id)
        options = getattr(state, "attributes", {}).get("options")
    except Exception:  # noqa: BLE001 — no readable select, nothing to map
        return wanted
    if not isinstance(options, (list, tuple)) or not options:
        return wanted
    options = [str(o) for o in options]
    if wanted in options:
        return wanted
    names = _labels(hass, str(entity_id), options)
    for option, codes in _codes(hass, str(entity_id), options).items():
        names = {**names, option: [*names.get(option, []), *codes]}
    picked = pick_listed(options, wanted, names)
    if picked != wanted:
        log_on_change(
            _LOGGER, f"listed_option:{entity_id}:{wanted}", logging.DEBUG,
            "%s: '%s' is not an option it lists — it maps to '%s' (#1039, #1610)",
            entity_id, wanted, picked)
    return picked


def unlisted_options(hass: Any, entity_id: Any, wanted: Any,
                     exact: bool = False) -> Optional[List[str]]:
    """(#1544) The options ``entity_id`` lists when NONE of them is
    ``wanted``, else None.

    None means "send it as before": the option is listed, or nobody can say
    (the entity is not loaded, or it names no options). Home Assistant
    refuses an unlisted option on every try, so a caller that gets a list
    here sends nothing and says so. ``exact``: for a caller that writes the
    value as it is, without :func:`listed_option`."""
    if not isinstance(wanted, str) or not wanted or not entity_id:
        return None
    try:
        options = getattr(hass.states.get(entity_id), "attributes", {}).get("options")
    except Exception:  # noqa: BLE001 — no readable select, nobody can say
        return None
    if not isinstance(options, (list, tuple)) or not options:
        return None
    listed = [str(o) for o in options]
    sent = wanted if exact else listed_option(hass, entity_id, wanted)
    return None if sent in listed else listed
