"""SEM buttons — one-press actions that were Developer-Tools-only.

(2.1 audit, item 8) The battery-night backfill existed as a service with
log-only feedback. A button on the device + a persistent notification with
the recovered-nights count make it exist for people who do not read logs.
"""
from __future__ import annotations

import logging
from typing import Any

from homeassistant.components.button import ButtonEntity, ButtonEntityDescription
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .utils.device_names import charger_display_name  # (#1053)
from .const import DOMAIN
from .coordinator import SEMCoordinator
from .coordinator.install_modules import kept_descriptions, presence_of
from .entity import SEMEntity
from .entity_sweep import report_built_keys
from .sensor import _fix_entity_ids

type SEMConfigEntry = ConfigEntry[SEMCoordinator]

_LOGGER = logging.getLogger(__name__)

PARALLEL_UPDATES = 0  # Coordinator handles all updates

BUTTONS: tuple[ButtonEntityDescription, ...] = (
    ButtonEntityDescription(
        key="backfill_battery_nights",
        entity_category=EntityCategory.CONFIG,
    ),
)


async def async_setup_entry(
    hass: HomeAssistant, entry: SEMConfigEntry, async_add_entities: AddEntitiesCallback,
) -> None:
    coordinator: SEMCoordinator = entry.runtime_data
    # (#923) The battery-night backfill is a battery entity.
    static_descriptions = kept_descriptions("button", BUTTONS, presence_of(coordinator))
    entities: list[Any] = [SEMButton(coordinator, d) for d in static_descriptions]

    # (#980) One Pause button per charger. It applies the duration dropdown
    # beside it — which is how the same button also cancels.
    full_config = {**entry.data, **entry.options}
    for _cidx, charger_cfg in enumerate(full_config.get("ev_chargers") or []):
        if not isinstance(charger_cfg, dict):
            continue
        cid = charger_cfg.get("id", "ev_charger")
        entities.append(SEMChargerPauseButton(
            coordinator,
            ButtonEntityDescription(
                key=f"charger_{cid}_pause_charging",
                entity_category=EntityCategory.CONFIG,
            ),
            entry, cid, charger_display_name(hass, charger_cfg, _cidx),
        ))

    async_add_entities(entities)
    # (#980) The sweep below deletes any button whose key it does not
    # recognise, so it must be told about the per-charger ones. Without
    # this they are registered and removed again in the same second —
    # which no unit test saw, and .175 showed on the first deploy.
    all_descriptions = list(static_descriptions) + [
        e.entity_description for e in entities
        if isinstance(e, SEMChargerPauseButton)
    ]
    # ``self.entity_id`` below is honoured only at FIRST registration; an
    # install that registered the button before the #815 id line existed
    # keeps the derived id (the .175 rig held
    # ``button.garden_sem_rebuild_battery_night_history`` on 01.09.2026).
    # Same registry repair switch/number/sensor run at setup.
    _fix_entity_ids(hass, entry, all_descriptions, "button")
    report_built_keys(hass, entry, "button", (d.key for d in all_descriptions))


class SEMButton(SEMEntity, ButtonEntity):
    _platform_domain = "button"

    def __init__(self, coordinator: Any, description: ButtonEntityDescription) -> None:
        super().__init__(coordinator, description)
        self._attr_unique_id = f"sem_{description.key}"
        self._attr_translation_key = description.key

    async def async_press(self) -> None:
        if self.entity_description.key == "backfill_battery_nights":
            # (review) blocking: the action raises when it cannot run (#1523),
            # and only a call that is waited for brings that to the press —
            # unwaited, it was a traceback in the log and a silent button.
            await self.hass.services.async_call(
                DOMAIN, "backfill_battery_nights", {"days": 365}, blocking=True,
            )


class SEMChargerPauseButton(SEMEntity, ButtonEntity):
    """(#980) "Pause charging" — for as long as the dropdown beside it says.

    @RienduPre wanted to stop a charger for a while without opening his
    Wallbox app. What SEM adds is not a new kind of stop: it is the mode he
    would have picked anyway — Off, which is hands-off and starts no fight
    with a box that restarts itself — plus the part he cannot do himself,
    which is remembering to put it back.

    The button always applies the dropdown, so two entities give three
    gestures: pause, re-arm with a different duration, and *Resume now*.
    All of the thinking is in ``charge_pause.press``, which is pure; this
    writes what it returns.
    """

    _platform_domain = "button"
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, coordinator: Any, description: ButtonEntityDescription,
                 entry: ConfigEntry, charger_id: str,
                 charger_name: str = "EV Charger") -> None:
        super().__init__(coordinator, description, charger_id=charger_id)
        self._attr_unique_id = f"{entry.entry_id}_{description.key}"
        # (#677) the BARE key translates; the charger rides a placeholder.
        self._attr_translation_key = "pause_charging"
        self._attr_translation_placeholders = {"charger": charger_name}
        self._entry = entry
        self._charger_id = charger_id

    def _charger_cfg(self) -> dict[str, Any]:
        for c in (self.coordinator.config.get("ev_chargers") or []):
            if isinstance(c, dict) and (c.get("id") or "ev_charger") == self._charger_id:
                return c
        return {}

    async def async_press(self) -> None:
        import homeassistant.util.dt as dt_util

        from .coordinator.charge_pause import press

        cfg = self._charger_cfg()
        # (#980) The duration is ONE global choice — see select.py. Each
        # charger keeps its own button, so pausing one and leaving the
        # other running still works; only the "how long" is shared.
        from .coordinator.charge_pause import DEFAULT_PAUSE_DURATION
        option = self.coordinator.config.get(
            "pause_duration", DEFAULT_PAUSE_DURATION)
        writes = press(cfg, option, dt_util.now())

        from . import persist_per_charger_option
        for key, value in writes.items():
            persist_per_charger_option(
                self.hass, self._entry, self.coordinator,
                self._charger_id, key, value,
            )
        _LOGGER.info(
            "Charger %s: pause button — %s", self._charger_id,
            ", ".join(f"{k}={v}" for k, v in writes.items()) or "nothing to do",
        )
