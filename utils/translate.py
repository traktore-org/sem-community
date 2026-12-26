"""Shared translation helper for dynamic text (#62).

Loads translations from dashboard/translations.json (single source of truth)
and provides get_text() for Python code that generates user-visible strings.
"""
import json
import logging
import os
from typing import Any, Dict, Optional

from homeassistant.core import HomeAssistant

_LOGGER = logging.getLogger(__name__)

# Module-level cache — loaded once per HA restart
_translations_cache: Optional[Dict[str, Dict[str, str]]] = None


def _load_translations() -> Dict[str, Dict[str, str]]:
    """Load translations from dashboard/translations.json."""
    global _translations_cache
    if _translations_cache is not None:
        return _translations_cache

    path = os.path.join(
        os.path.dirname(os.path.dirname(__file__)),
        "dashboard", "translations.json",
    )
    try:
        with open(path, "r", encoding="utf-8") as f:
            _translations_cache = json.load(f)
    except (OSError, ValueError) as e:
        _LOGGER.warning("Could not load translations: %s", e)
        _translations_cache = {}
    return _translations_cache


def preload_translations() -> None:
    """Warm the module cache from a worker thread.

    ``_load_translations`` opens dashboard/translations.json lazily on the
    first ``get_text`` call — which happens inside the event loop (caught
    live as "Detected blocking call to open", utils/translate.py:30).
    Setup calls this via ``hass.async_add_executor_job`` so the one-and-
    only file read happens off-loop; every later call hits the cache.
    """
    _load_translations()


# (#1561) Home Assistant calls Norwegian "nb". Nynorsk and the old "no"
# read the same table.
_LANGUAGE_ALIASES = {"no": "nb", "nn": "nb"}


def _table_for(lang: str) -> Dict[str, str]:
    """The table for a Home Assistant language: itself, its base language
    (zh-Hans → zh, de-CH → de), an alias, else English."""
    translations = _load_translations()
    base = lang.split("-", 1)[0]
    for name in (lang, base, _LANGUAGE_ALIASES.get(base, "")):
        table = translations.get(name)
        if table is not None:
            return table
    return translations.get("en", {})


def get_text(hass: HomeAssistant, key: str, default: str = "", **kwargs: Any) -> str:
    """Get translated text for a key.

    Args:
        hass: HomeAssistant instance (for language detection).
        key: Translation key (e.g. "state_solar_charging_active").
        default: Fallback if key not found (English text).
        **kwargs: Format variables (e.g. soc=95, power=1000).

    Returns:
        Translated and formatted string.
    """
    text = _table_for(hass.config.language or "en").get(key, default)

    if kwargs:
        try:
            text = text.format(**kwargs)
        except (KeyError, IndexError, ValueError):
            # If formatting fails, return unformatted text
            pass

    return text
