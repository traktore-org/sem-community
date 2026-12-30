"""GoodWeBatteryAdapter — GoodWe inverters.

GoodWe uses mode-based forced charge ("Eco Charge" mode) rather than
a direct service call. Discharge limit still uses ``number.set_value``
where supported.
"""
from __future__ import annotations

import logging
from typing import Any, TYPE_CHECKING, cast

from ..charger_types import BatteryIntent
from ..power_control import async_write_power_setpoint
from .base import BatteryControlAdapter

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

_LOGGER = logging.getLogger(__name__)


class GoodWeBatteryAdapter(BatteryControlAdapter):
    #: (#1427) the limit is written in watts only (no percent base)
    PERCENT_LIMIT_OK = False
    def __init__(self, hass: HomeAssistant, config: dict[str, Any]) -> None:
        super().__init__(hass, config)
        self._discharge_control_entity = config.get(
            "battery_discharge_control_entity", "",
        )
        self._max_discharge_w = float(
            config.get("battery_max_discharge_power", 5000),
        )
        # Lazy import the existing forced-charge adapter
        from .force_charge import GoodWeChargeAdapter
        self._charge_adapter = GoodWeChargeAdapter(hass, config)

    @property
    def max_charge_power_w(self) -> float:
        return float(self._config.get("battery_max_charge_power", 5000))

    @property
    def max_discharge_power_w(self) -> float:
        return cast(float, self._max_discharge_w)

    @property
    def supports_forced_charge(self) -> bool:
        # (#1509, class 26) The charge sets the work mode select and refuses
        # without it, and setup never writes that setting: no select, no
        # charge. The plan asks the same, so it plans none it can't run.
        return bool(self._charge_adapter.charge_actuator())

    async def command_normal(self) -> None:
        # (#1181) Off and the unload hand-back come here: only the stop sets
        # the work mode back, so a forced charge SEM started is stopped
        # first. A failed stop records no NORMAL; the rest still goes out.
        stopped = await self._stop_own_charge()
        await self._zero_setpoint()  # #523 mutual exclusion (#1005)
        await self._apply_discharge_limit(self._max_discharge_w)
        self._clear_no_limit_error()                    # (#1066)
        if stopped:
            self._last_intent = BatteryIntent.NORMAL

    async def command_limit_discharge(self, watts: float) -> None:
        await self._zero_setpoint()  # #523 mutual exclusion (#1005)
        if self._discharge_limit_unwritable():          # (#1066)
            self._last_intent = BatteryIntent.LIMIT_DISCHARGE
            return
        watts = max(0.0, min(watts, self._max_discharge_w))
        if self._limit_already_sent(watts):
            self._last_intent = BatteryIntent.LIMIT_DISCHARGE
            return
        await self._apply_discharge_limit(watts)
        self._last_intent = BatteryIntent.LIMIT_DISCHARGE

    async def command_force_charge(
        self, target_soc: float, charge_power_w: float, duration_min: int,
    ) -> None:
        await self._zero_setpoint()  # #523 mutual exclusion (#1005)
        from .force_charge import ChargeCommand, ChargeCommandStatus
        cmd = ChargeCommand(
            target_soc=target_soc,
            max_power_w=charge_power_w,
            duration_minutes=duration_min,
        )
        # #589 3b (honest result): record FORCE_CHARGE only when the delegate
        # didn't FAIL — a failed charge must retry next cycle, not masquerade
        # as charging. Mirrors the huawei/generic adapters.
        status = await self._charge_adapter.start_forced_charge(cmd)
        if getattr(status, "status", None) is ChargeCommandStatus.FAILED:
            self._last_error: str | None
            self._last_error = "start_forced_charge failed"
            if getattr(self._charge_adapter, "owes_stop", False) is True:
                # (#1516) a start the integration refused may still have
                # landed: a STOP of an earlier cycle must not latch its stop
                self._last_intent = None
        else:
            self._last_error = None
            self._last_intent = BatteryIntent.FORCE_CHARGE

    async def command_stop_force_charge(self) -> None:
        if self._force_charge_already_stopped():
            return  # (#757) already stopped — a repeat is noise, not a command
        ok = await self._zero_setpoint()  # #523 mutual exclusion (#1005)
        from .force_charge import ChargeCommandStatus
        status = await self._charge_adapter.stop_forced_charge()
        # #757 honest retry: a failed stop must not record the intent, or the
        # guard above would suppress the retry (#589 class 4).
        if status.status is ChargeCommandStatus.FAILED:
            self._last_error = f"stop_forced_charge failed: {status.message}"
            return
        if not ok:
            self._last_error = "mutual-exclusion zero-write failed on stop"
            return
        self._last_error = None
        self._last_intent = BatteryIntent.STOP_FORCE_CHARGE

    async def _apply_discharge_limit(self, watts: float, *,
                                     force: bool = False) -> None:
        if self._limit_not_mine(watts, force):          # (#1178)
            return
        if not self._discharge_control_entity:
            self._last_discharge_limit_w = watts
            return
        if self._percent_limit_unwritable():            # (#1158, #1427)
            return
        if await async_write_power_setpoint(
            self._hass,
            self._discharge_control_entity,
            watts,
            context="GoodWe battery discharge limit",
            force=force,
        ):
            self._last_discharge_limit_w = watts
