"""(#1525) "Fix sign" works again after a flip was over.

A flip is over when another sensor takes the name it was set on. The mark
is saved. A tap sets the flip anew, so the mark must go from the STORE too:
the reload saves the last cycle's state and reads it back. Here the real
action runs, and its reload keeps exactly what the store holds, as SEM's
unload does.
"""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from custom_components.solar_energy_management.tests.sign_homes_1525 import (
    bat, grid, signs,
)
from custom_components.solar_energy_management.tests.test_1523_action_exceptions import (
    _call, _entry, _handlers,
)
from custom_components.solar_energy_management.tests.test_1525_declared_sign import (
    _new, _rename,
)


class _Store:
    def __init__(self, state):
        self.state = state

    def set_sign_state(self, state):
        self.state = state


def _home_with_spent_flips(two: bool):
    src = [bat("sensor.a"), bat("sensor.b", n=2), grid()] if two else [bat("sensor.a"), grid()]
    home = _new(*src)
    names = ["sensor.a", "sensor.meter"] + (["sensor.b"] if two else [])
    home.registry = {e: ("sensor", "inv", str(i)) for i, e in enumerate(names)}
    home.cycle(9)
    cfg = {"grid_sign_user_flip": True,
           "grid_sign_user_flip_source": "combined:sensor.meter"}
    cfg |= ({"battery_sign_user_flip_sensors": ["sensor.b"]} if two
            else {"battery_sign_user_flip": True})
    home.reload(cfg=cfg)
    home.cycle()
    for e in ("sensor.b" if two else "sensor.a", "sensor.meter"):
        _rename(home, e, f"{e}_old")
        home.registry[e], home.way[e] = ("sensor", "inv", f"new {e}"), 1
    home.reload()
    home.cycle(9)
    return home, cfg


@pytest.mark.parametrize("two", [True, False])
@pytest.mark.parametrize("action", ["flip_grid_sign", "flip_battery_sign"])
async def test_one_tap_turns_a_spent_flip_on(action, two):
    home, cfg = _home_with_spent_flips(two)
    battery = 1 if two else 0
    at = -1 if action == "flip_grid_sign" else battery
    before = signs(home, home.cycle())
    assert before[at] == 1, "the flip is over"

    if action == "flip_battery_sign" and not two:
        # one battery: SEM takes its spent flip off the options (#1520)
        assert home.r.legacy_flip_cleared is True
        cfg["battery_sign_user_flip"] = False
    store = _Store(home.r.export_sign_state())
    entry = _entry(coordinator=SimpleNamespace(_sensor_reader=home.r, _storage=store))
    entry.options = dict(cfg)
    hass, handlers = await _handlers([entry])

    def _update(target, options):
        target.options = options
    hass.config_entries.async_update_entry = _update
    hass.config_entries.async_reload = AsyncMock()

    data = {"battery": "sensor.b"} if action == "flip_battery_sign" else {}
    answer = await handlers[action](_call(**data))
    assert answer["user_flip"] is True
    saved = home.save()
    home.cfg = dict(entry.options)
    home.start(store.state, *saved[1:])
    after = signs(home, home.cycle(3))
    assert after[at] == -1, "one tap is enough"
    home.reload()
    assert signs(home, home.cycle(3)) == after
