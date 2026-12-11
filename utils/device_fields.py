"""Read a device field that only a full device has.

Home Assistant has two kinds of device registry entry. A ``DeviceEntry`` has a
model, a manufacturer, a ``via_device_id`` and so on. A ``ChildDeviceEntry``
(a part of another device) has none of these.

Asking a child device for one of them still answers ``None``, through a
compatibility shim in Home Assistant. That shim walks the call stack on EVERY
access, logs "accesses ChildDeviceEntry.model, which does not exist on child
devices", and stops working in Home Assistant 2027.9. A scan that asks every
sensor's device for its model pays for that walk once per sensor, on the event
loop.

So a field that only a full device has is read through this module: a child
device answers ``None`` without being asked.
"""
from __future__ import annotations

from typing import Any


def device_only_field(device: Any, name: str) -> Any:
    """``device.<name>``, or ``None`` for a child device or no device."""
    if device is None:
        return None
    try:
        from homeassistant.helpers import device_registry as dr
        child = getattr(dr, "ChildDeviceEntry", None)
    except Exception:  # noqa: BLE001 — no registry module: nothing to tell apart
        child = None
    if child is not None and isinstance(device, child):
        return None
    return getattr(device, name, None)
