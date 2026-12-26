"""The base of every SEM entity (#1523).

One place for what the entity classes of all seven platforms repeated:
the name comes from the translations, every entity belongs to the one SEM
device, and the entity id is ``<platform>.sem_<key>`` in every language.

A class says how its ``unique_id`` and translation key are formed itself:
those differ per platform and must never change on an existing install.
"""

from __future__ import annotations

from homeassistant.helpers.entity import EntityDescription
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
        *,
        charger_id: str | None = None,
        battery_id: str | None = None,
    ) -> None:
        """Take the description, the device and the stable entity id."""
        super().__init__(coordinator)
        self.entity_description = description
        self._attr_device_info = device_info_for_key(
            coordinator,
            description.key,
            charger_id=charger_id,
            battery_id=battery_id,
        )
        # Per-item entities already name their item. HA would prepend the
        # device name ("Garage" + "Garage Power"), so keep their own name.
        self._attr_has_entity_name = not (
            description.key.startswith("charger_")
            or description.key.startswith("battery_b")
        )
        # A stable id in every language: without it Home Assistant builds
        # the id from the device and the translated name, which no card,
        # doc or automation can address.
        self.entity_id = f"{self._platform_domain}.sem_{description.key}"
