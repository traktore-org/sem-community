"""#1467 — "charge until 07:00" ends at the home's 07:00, also across a clock change.

The card now counts a typed time on the home's clock, as the voice command
does. The voice twin had its own fault: ``minutes_until_clock`` subtracted two
times of the same zone, which Python does on the wall clock, so on the night
the clock changes the charge ended an hour off (08:00 or 06:00). The spoken
end added the minutes on the wall clock the same way. Both now count real
minutes, as ``set_override`` does.
"""
from __future__ import annotations

import re
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock
from zoneinfo import ZoneInfo

import pytest

from ._now_helpers import forward_start_user_now
from homeassistant.helpers import intent
from custom_components.solar_energy_management.tests.ha_plugin import MockConfigEntry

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


def test_the_minutes_round_up_so_the_end_is_the_time_asked_for():
    now = datetime(2026, 12, 4, 21, 30, 40, tzinfo=ZRH)
    minutes = minutes_until_clock("07:00", now)
    assert minutes == 570
    end = datetime.fromtimestamp(now.timestamp() + minutes * 60, ZRH)
    assert end.strftime("%H:%M") == "07:00"


# The hour a clock change skips or repeats, from inside it: the same table as
# CHANGE_HOUR in dashboard/card/test/1467-home-clock.test.js, so the card and
# the voice command give the same minutes.
CHANGE_HOUR = [
    ("2026-10-25T01:10:00+00:00", "02:30", 20),          # 02:10, second pass
    ("2026-10-25T00:50:00+00:00", "02:30", 40),          # 02:50, first pass
    ("2026-03-29T01:10:00+00:00", "02:30", 23 * 60 + 20),  # 03:10, after the jump
    ("2026-03-29T00:00:00+00:00", "02:30", 90),          # 01:00, before the jump
]


@pytest.mark.parametrize("utc, until, minutes", CHANGE_HOUR)
def test_inside_a_clock_change_hour_voice_and_card_agree(utc, until, minutes):
    now = datetime.fromisoformat(utc).astimezone(ZRH)
    assert minutes_until_clock(until, now) == minutes


def _arith(text: str) -> int:
    """'23 * 60 + 20' → 1400 (sums of products of whole numbers only)."""
    total = 0
    for term in text.split("+"):
        product = 1
        for factor in term.split("*"):
            product *= int(factor.strip())
        total += product
    return total


def test_the_card_holds_the_same_table():
    card = (Path(__file__).resolve().parents[1] / "dashboard" / "card" / "test"
            / "1467-home-clock.test.js").read_text(encoding="utf-8")
    table = card[card.index("const CHANGE_HOUR = ["):]
    table = table[:table.index("];")]
    rows = re.findall(r"\['(\S+?)Z', '(\d\d:\d\d)', ([\d\s*+]+)\]", table)
    got = [(iso + "+00:00", until, _arith(expr)) for iso, until, expr in rows]
    assert got == CHANGE_HOUR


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
