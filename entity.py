"""The base of every SEM entity (#1523).

One place for what the entity classes of all seven platforms repeated:
the name comes from the translations, every entity belongs to the one SEM
device, and the entity id is ``<platform>.sem_<key>`` in every language.

A class says how its ``unique_id`` and translation key are formed itself:
those differ per platform and must never change on an existing install.
"""

from __future__ import annotations

from typing import Any

from homeassistant.helpers.entity import DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .coordinator import SEMCoordinator
from .utils.device_info import device_info_for_key


class SEMEntity(CoordinatorEntity[SEMCoordinator]):
    """Base class of all SEM entities."""

    _attr_has_entity_name = True

    #: The platform a subclass belongs to: "sensor", "number", …
    _platform_domain: str

    @property
    def device_info(self) -> DeviceInfo:
        """Return the device info for this entity."""
        return device_info_for_key(self.coordinator, self.entity_description.key)
