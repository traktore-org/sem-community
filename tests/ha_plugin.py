"""One door to Home Assistant's test helpers (#1313).

Home Assistant ships its own test plugin, ``pytest-homeassistant``, from
2026.12 on, one release per HA version. The older HA versions SEM still
supports are reached through ``pytest-homeassistant-custom-component``,
which is retired (last release: HA 2026.10.4). A venv holds exactly one
of the two. Tests import helpers from here, never from a plugin by name:

    from custom_components.solar_energy_management.tests.ha_plugin import (
        MockConfigEntry,
    )

When the last rung on the retired plugin goes, delete ``_OLD`` here; no
test changes.
"""
from __future__ import annotations

import importlib
import importlib.util
from typing import Any

_NEW = "pytest_homeassistant"
_OLD = "pytest_homeassistant_custom_component"

#: Where helpers live inside either plugin, in lookup order.
_HELPER_MODULES = ("common", "components.recorder.common")


def _installed(name: str):
    try:
        return importlib.util.find_spec(name)
    except (ImportError, ValueError):
        return None


#: The installed plugin's spec, or None when the venv has neither.
SPEC = _installed(_NEW) or _installed(_OLD)
#: Its import name ("pytest_homeassistant" on HA 2026.12 and newer).
NAME = SPEC.name if SPEC is not None else None
HAS_PLUGIN = SPEC is not None


def __getattr__(name: str) -> Any:
    """Find a helper (MockConfigEntry, async_fire_time_changed, …)."""
    if name.startswith("__") or NAME is None:
        raise AttributeError(name)
    for sub in _HELPER_MODULES:
        try:
            module = importlib.import_module(f"{NAME}.{sub}")
        except ImportError:
            continue
        if hasattr(module, name):
            return getattr(module, name)
    raise AttributeError(f"{NAME} has no test helper {name!r}")
