"""(#1518) The home battery's saved size in force: ONE answer.

SEM saves a size for every home (``battery_capacity_kwh``; 15 kWh when
nobody typed one). Home Assistant's Energy settings can hold the real one.
Every reader of the saved size asks ``saved_home_size``:

* the saved value, exactly as ``config.get`` gives it; but
* the size from the Energy settings, while the user set NO size in SEM:
  neither the home's (the default is no pick) nor one battery's.

The sensor reader works the Energy size out once per cycle and notes it ON
the coordinator's config object (``HomeConfig.energy_battery_kwh``), never
in it: it is no setting and no key, so nothing that saves, copies or lists
the config can carry it. A plain dict has none and reads as saved.
"""
from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Optional

from ..consts.core import DEFAULT_BATTERY_CAPACITY_KWH

SIZE_KEY = "battery_capacity_kwh"
PACK_SIZES_KEY = "battery_capacity_kwhs"


class HomeConfig(dict[str, Any]):
    """The coordinator's config, with the home's size from the Energy
    settings beside it as an attribute. ``dict(config)`` and every save
    see the keys only."""

    energy_battery_kwh: Optional[float] = None


def with_energy_size(config: Any) -> dict[str, Any]:
    """A copy that keeps the Energy size beside it (the what-if's baseline
    is the install as it runs)."""
    out = HomeConfig(config if isinstance(config, Mapping) else {})
    out.energy_battery_kwh = getattr(config, "energy_battery_kwh", None)
    return out


def _number(value: Any) -> Optional[float]:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def picked_size(value: Any) -> Optional[float]:
    """A battery size the user set. The size every home starts with is no
    pick: it cannot be told from one nobody typed."""
    size = _number(value)
    if size is None or size <= 0 or size == float(DEFAULT_BATTERY_CAPACITY_KWH):
        return None
    return size


def no_own_size(config: Any) -> bool:
    """Did the user set no battery size in SEM at all: not the home's, and
    not one battery's?"""
    if not isinstance(config, Mapping):
        return False
    if picked_size(config.get(SIZE_KEY)) is not None:
        return False
    packs = config.get(PACK_SIZES_KEY)
    if isinstance(packs, (list, tuple)):
        return not any((_number(size) or 0.0) > 0 for size in packs)
    return True


def energy_size_in_force(config: Any) -> Optional[float]:
    """The home's size from the Energy settings when it is the one in
    force, else None."""
    if not isinstance(config, Mapping):
        return None
    size = _number(getattr(config, "energy_battery_kwh", None))
    if size is None or size <= 0 or not no_own_size(config):
        return None
    return size


def saved_home_size(config: Any, default: Any = None) -> Any:
    """What ``config.get("battery_capacity_kwh", default)`` gave every
    reader, except while the Energy settings' size is in force."""
    size = energy_size_in_force(config)
    if size is not None:
        return size
    return config.get(SIZE_KEY, default)


def note_energy_size(config: Any, kwh: Optional[float]) -> None:
    """The reader's note of the Energy settings' size; None takes it away."""
    if isinstance(config, HomeConfig):
        config.energy_battery_kwh = (
            float(kwh) if kwh is not None and kwh > 0 else None)
