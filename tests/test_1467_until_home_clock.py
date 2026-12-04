"""#1467 — "charge until 07:00" ends at the home's 07:00, also across a clock change.

The card now counts a typed time on the home's clock, as the voice command
does. The voice twin had its own fault: ``minutes_until_clock`` subtracted two
times of the same zone, which Python does on the wall clock, so on the night
the clock changes the charge ended an hour off (08:00 or 06:00). The spoken
end added the minutes on the wall clock the same way. Both now count real
minutes, as ``set_override`` does.
"""
from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace
from unittest.mock import MagicMock
from zoneinfo import ZoneInfo

import pytest

from ._now_helpers import forward_start_user_now
from homeassistant.helpers import intent
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.solar_energy_management.assist_intents import (
    INTENT_CHARGE_NOW_UNTIL,
    async_register_intents,
    minutes_until_clock,
)
from custom_components.solar_energy_management.const import DOMAIN

ZRH = ZoneInfo("Europe/Zurich")


@pytest.mark.parametrize("now, until, minutes", [
    # an ordinary night: 22:00 to 07:00 is nine hours
    (datetime(2026, 12, 4, 22, 0, tzinfo=ZRH), "07:00", 9 * 60),
    # 28 March: the clock jumps 02:00 → 03:00, so 07:00 is eight hours away
    (datetime(2026, 3, 28, 22, 0, tzinfo=ZRH), "07:00", 8 * 60),
    # 24 October: the clock goes back 03:00 → 02:00, so 07:00 is ten hours away
    (datetime(2026, 10, 24, 22, 0, tzinfo=ZRH), "07:00", 10 * 60),
    # 02:30 does not exist on 29 March: it is read as 03:30, 90 minutes on
    (datetime(2026, 3, 29, 1, 0, tzinfo=ZRH), "02:30", 90),
    # a time already past today is tomorrow's, across the change too
    (datetime(2026, 3, 28, 23, 0, tzinfo=ZRH), "22:00", 22 * 60),
])
def test_minutes_until_a_clock_time_are_real_minutes(now, until, minutes):
    assert minutes_until_clock(until, now) == minutes
    # the end those minutes give is the time asked for on the home's clock
    end = datetime.fromtimestamp(now.timestamp() + minutes * 60, ZRH)
    assert end.strftime("%H:%M") == ("03:30" if until == "02:30" else until)


@pytest.fixture(autouse=True)
def _register(hass):
    async_register_intents(hass)


async def test_the_spoken_end_is_the_time_asked_for_across_a_clock_change(hass, freezer):
    await hass.config.async_set_time_zone("Europe/Zurich")
    freezer.move_to("2026-03-28T21:00:00+00:00")         # 22:00 in Zurich
    coord = SimpleNamespace(hass=hass, _observer_mode=False,
                            config={"assist_write_intents_enabled": True,
                                    "ev_chargers": [{"id": "keba", "name": "Garage"}]},
                            set_plan_override=MagicMock(), clear_plan_override=MagicMock())
    forward_start_user_now(coord)
    entry = MockConfigEntry(domain=DOMAIN, title="SEM")
    entry.add_to_hass(hass)
    entry.runtime_data = coord
    r = await intent.async_handle(hass, "t", INTENT_CHARGE_NOW_UNTIL,
                                  {"until": {"value": "07:00"}})
    args, kwargs = coord.set_plan_override.call_args
    assert args[:3] == ("keba", "force", 8 * 60)
    assert kwargs == {"user_now": True, "fixed_end": True}
    assert r.speech["plain"]["speech"] == "Charging now, until 07:00."
