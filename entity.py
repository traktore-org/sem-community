"""The base of every SEM entity (#1523).

One place for what the entity classes of all seven platforms repeated:
the name comes from the translations, every entity belongs to the one SEM
device, and the entity id is ``<platform>.sem_<key>`` in every language.

A class says how its ``unique_id`` and translation key are formed itself:
those differ per platform and must never change on an existing install.
"""

from __future__ import annotations

from homeassistant.helpers.entity import DeviceInfo, EntityDescription
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .coordinator import SEMCoordinator
from .utils.device_info import device_info_for_key


class SEMEntity(CoordinatorEntity[SEMCoordinator]):
    """Base class of all SEM entities."""

    _attr_has_entity_name = True

    #: The platform a subclass belongs to: "sensor", "number", …
    _platform_domain: str

    def __init__(
        self, coordinator: SEMCoordinator, description: EntityDescription,
    ) -> None:
        """Take the description, the device and the stable entity id."""
        super().__init__(coordinator)
        self.entity_description = description
        # A stable id in every language: without it Home Assistant builds
        # the id from the device and the translated name, which no card,
        # doc or automation can address.
        self.entity_id = f"{self._platform_domain}.sem_{description.key}"

    @property
    def device_info(self) -> DeviceInfo:
        """Return the device info for this entity."""
        return device_info_for_key(self.coordinator, self.entity_description.key)
