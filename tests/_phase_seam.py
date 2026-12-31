"""(#1462) A charger device's one hardware seam, for phase-switch tests.

Every real charger device carries ``send(domain, service, data, why=)``:
observer mode withholds there, a yielded charger's write is held back
there, and the command is booked in the ledger there. The phase-switch
tick writes ONLY through it; its old raw-service fallback is gone. Test
hosts built from a ``SimpleNamespace`` get the same seam here: it withholds
under the host's observer mode and otherwise sends through the host's
``hass.services.async_call``, so the tests' existing assertions on that
call still read what went out.
"""
from __future__ import annotations

from types import SimpleNamespace


def seam_for(host):
    """An async ``send`` bound to ``host`` (observer withholds)."""
    async def send(domain, service, data, why=None):
        if getattr(host, "_observer_mode", False):
            return False
        await host.hass.services.async_call(domain, service, data, blocking=False)
        return True
    return send


def give_seam(host, device=None):
    """Give ``device`` (or a bare stand-in) the host's seam; return it."""
    dev = device if device is not None else SimpleNamespace()
    if not callable(getattr(dev, "send", None)):
        dev.send = seam_for(host)
    return dev


def bind_tick(host):
    """Bind ``_phase_switch_tick`` so a call without ``device=`` uses a
    seamed stand-in, and a device passed in gets the seam if it lacks one."""
    from custom_components.solar_energy_management.coordinator import ev_control
    raw = ev_control.EVControlMixin._phase_switch_tick
    host._seam_device = give_seam(host)

    async def tick(*args, **kwargs):
        dev = kwargs.get("device")
        kwargs["device"] = give_seam(host, dev) if dev is not None else host._seam_device
        return await raw(host, *args, **kwargs)

    host._phase_switch_tick = tick
    return host
