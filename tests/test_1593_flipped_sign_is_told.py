"""(#1593) A sensor the user turned by hand is told when the counters disagree.

A false Repair asked homes to flip a battery sign that was right (#1578).
Such a home reads its battery backwards from then on. The check saw it on
the first day with a strong charge, but while the user's flip was on, a
sensor of the Standard kind got no Repair at all: nothing led back.

The flip stays the last word on the sign: SEM turns nothing. But what the
counters say over hours is now said under a flip too, with a text of its
own that names the flip.

Also pinned here, from the same review:

* a small battery that never moves 100 W in one direction is still judged
  by the other; one that never moves 100 W at all is not judged (the price
  of not taking a battery's standby use for a direction);
* the share of strong energy a counter step needs (80 %), on both sides;
* weak energy is told by the average power between two reads.
"""
from __future__ import annotations

import pytest

from custom_components.solar_energy_management.coordinator import sensor_reader as sr
from custom_components.solar_energy_management.coordinator.sign_audit import (
    HeldDirection,
)
from custom_components.solar_energy_management.tests.sign_homes_1525 import (
    FLIP, Home, bat, grid,
)

from .test_1578_weak_battery_sign import (  # noqa: F401 — ``repairs`` is a fixture
    FLEET, RIGHT, New, _days, _pack, _steps, repairs,
)

TOLD = sr._ri.SIGN_FLIP_DISAGREES
BATTERY_FLIP = {"battery_sign_user_flip": True}


# ── 1. A flip on a right sign is told, and the way back works ───────────────

def test_a_right_sign_flipped_by_hand_is_told_within_a_day(repairs):
    """The reporter's state after the false Repair: the sensor is right,
    the flip is on, SEM reads the 1.3 kW solar charge as a discharge."""
    home = _pack(cfg=BATTERY_FLIP)
    _days(home, 1)
    assert repairs == {"battery": (TOLD, "sensor.a")}
    # SEM turned nothing: the flip is still the sign in use
    assert home.r._battery_sign_inverted[FLEET] is False
    assert home.r.battery_sign_from() == "turned"


def test_tapping_flip_again_clears_it_and_the_sign_is_right(repairs):
    home = _pack(cfg=BATTERY_FLIP)
    _days(home, 1)
    assert repairs == {"battery": (TOLD, "sensor.a")}

    home.reload(cfg={})                       # the tap: the flip is off
    seen = []
    _days(home, 2, seen=seen)
    assert repairs == {}
    assert not any(seen[-8640:]), "and it stays away, the second day"


def test_a_flip_on_a_right_sign_is_not_told_by_nights_at_rest(repairs):
    """No strong flow, no answer: the standby use says nothing (#1578),
    under a flip either."""
    home = _pack(cfg=BATTERY_FLIP)
    seen = []
    _days(home, 3, charge_w=15.0, seen=seen)
    assert repairs == {} and not any(seen)


def test_a_flip_that_made_the_sign_right_is_left_alone(repairs):
    """The sensor counts Home Assistant's way and SEM had not learned it:
    the user's flip is what makes SEM read right. Nothing to say."""
    home = _pack(way={"sensor.a": -1}, cfg=BATTERY_FLIP)
    seen = []
    _days(home, 3, seen=seen)
    assert repairs == {} and not any(seen)


def test_a_grid_meter_flipped_the_wrong_way_is_told_too(repairs):
    home = _pack()
    home.cycle()
    home.reload(cfg=home.r.user_flip_options(FLIP, True))    # the two taps
    _days(home, 1)
    assert repairs == {"battery": (TOLD, "sensor.a"),
                       "grid": (TOLD, "sensor.meter")}
    assert home.cycle().grid_power > 0, "SEM turned nothing: still flipped"


def test_a_grid_flip_that_corrects_a_wrong_lock_is_left_alone(repairs):
    """The meter counts Home Assistant's way and SEM's lock says it does
    not. The user's flip is what makes SEM read right. The grid's check
    looks below the flip and sees the wrong lock: that must not come out
    as "your flip is wrong"."""
    home = _pack(way={"sensor.meter": -1})
    home.cycle()
    flip = {k: v for k, v in home.r.user_flip_options(FLIP, True).items()
            if k.startswith("grid")}
    home.reload(cfg=flip)
    seen = []
    _days(home, 2, seen=seen)
    assert home.cycle().grid_power < 0, "import reads as import"
    assert "grid" not in repairs and not any("grid" in s for s in seen)


def test_two_batteries_only_the_one_flipped_wrongly_is_told(repairs):
    store = {**RIGHT, "battery_detected": {"b1": True, "b2": True},
             "battery_inverted": {"b1": False, "b2": False},
             "battery_learned_on": {"b1": "sensor.a", "b2": "sensor.b"}}
    home = Home(New, bat("sensor.a", n=1), bat("sensor.b", n=2), grid(),
                store=store, way={"sensor.b": 1},
                cfg={sr.SensorReader.BATTERY_FLIP_SENSORS_KEY: ["sensor.b"]})
    _days(home, 1, units=(1, 2))
    assert repairs == {"battery_b2": (TOLD, "sensor.b")}


# ── 2. The other stories keep their place ───────────────────────────────────

def _story(kind, inverted, flipped, verdict, before_flip=False):
    """What ``_sign_story`` picks for a sensor with a lasting verdict."""
    home = _pack()
    lasting = sr.LastingVerdict()
    lasting.verdict = verdict
    home.r._sign_verdicts["sensor.x"] = (bool(inverted) != flipped, lasting)
    return home.r._sign_story("sensor.x", kind, inverted, flipped, None,
                              checked_before_flip=before_flip)


@pytest.mark.parametrize("kind, inverted, flipped, verdict, story", [
    # not flipped: as before
    ("standard", False, False, "contradicts", sr._ri.SIGN_LEARNED_UNSURE),
    ("standard", False, False, "agrees", None),
    ("standard", False, False, None, None),
    # flipped, nothing fixed declared: told only when the counters disagree
    ("standard", False, True, "contradicts", TOLD),
    ("standard", True, True, "contradicts", TOLD),
    ("standard", False, True, "agrees", None),
    ("standard", False, True, None, None),
    # flipped against a fixed declaration ("Inverted": read as it is):
    # "set in two places"; but when the counters disagree with what SEM
    # reads, the flip is the thing to undo, and that is said first
    ("inverted", False, True, "contradicts", TOLD),
    ("inverted", False, True, "agrees", sr._ri.SIGN_DECLARED_TURNED),
    ("inverted", False, True, None, sr._ri.SIGN_DECLARED_TURNED),
    # the flip is what makes SEM follow the declaration, and the counters
    # disagree: SEM follows the FLIP, so the flip is named, not the
    # Energy settings
    ("inverted", True, True, "contradicts", TOLD),
    ("inverted", True, True, "agrees", None),
    ("per_direction", True, True, "contradicts", TOLD),
    ("per_direction", False, False, "contradicts", sr._ri.SIGN_SENSORS_SWAPPED),
])
def test_each_case_gets_its_own_story(kind, inverted, flipped, verdict, story):
    assert _story(kind, inverted, flipped, verdict) == story


@pytest.mark.parametrize("flipped, below_the_flip, story", [
    # no flip: the grid's answer is about the direction in use, as it is
    (False, "contradicts", sr._ri.SIGN_LEARNED_UNSURE),
    (False, "agrees", None),
    # a flip: its answer is about the direction below the flip
    (True, "agrees", TOLD),              # that one was right: the flip is not
    (True, "contradicts", None),         # that one was wrong: the flip mends it
    (True, None, None),
])
def test_the_grids_answer_is_read_from_below_the_flip(flipped, below_the_flip, story):
    assert _story("standard", False, flipped, below_the_flip,
                  before_flip=True) == story


def test_a_change_of_the_direction_in_use_starts_the_answer_again():
    """An answer belongs to the direction it was made on. The tap changes
    that direction, so what the counters said before says nothing about it:
    "contradicts" from before the flip must not come out as "your flip is
    wrong" the moment it is tapped."""
    home = _pack()
    said = sr.LastingVerdict()
    said.verdict = "contradicts"
    home.r._sign_verdicts["sensor.x"] = (False, said)
    assert home.r._sign_story("sensor.x", "standard", False, False, None) == (
        sr._ri.SIGN_LEARNED_UNSURE)

    assert home.r._sign_story("sensor.x", "standard", False, True, None) is None
    now, fresh = home.r._sign_verdicts["sensor.x"]
    assert now is True and fresh is not said and fresh.said is None
    # …and back: the old answer does not return either
    assert home.r._sign_story("sensor.x", "standard", False, False, None) is None
    # the lock and the flip both changed, the direction in use did not: kept
    kept = sr.LastingVerdict()
    kept.verdict = "contradicts"
    home.r._sign_verdicts["sensor.y"] = (True, kept)
    assert home.r._sign_story("sensor.y", "standard", True, False, None) == (
        sr._ri.SIGN_LEARNED_UNSURE)
    assert home.r._sign_story("sensor.y", "standard", False, True, None) == TOLD
    assert home.r._sign_verdicts["sensor.y"][1] is kept


async def test_the_repair_itself_carries_the_new_text(hass, monkeypatch):
    """The other tests watch which story is picked. This one raises it for
    real: the Repair's text key, its blank and where "Learn more" leads."""
    from homeassistant.helpers import issue_registry as ir

    from custom_components.solar_energy_management.const import DOMAIN
    from custom_components.solar_energy_management.coordinator import repair_issues

    monkeypatch.undo()                      # the real raise, not the fixture's
    repair_issues.raise_sign_direction(hass, "battery", TOLD, sensor="sensor.a")
    issue = ir.async_get(hass).async_get_issue(DOMAIN, "sign_direction_battery")
    assert issue is not None
    assert issue.translation_key == "sign_flip_disagrees"
    assert issue.translation_placeholders == {"sensor": "sensor.a"}
    assert issue.severity is ir.IssueSeverity.WARNING and issue.is_persistent is False
    assert issue.learn_more_url.endswith(
        "docs/TROUBLESHOOTING.md#the-direction-of-a-power-sensor-is-in-doubt")
    repair_issues.clear_sign_direction(hass, "battery")
    assert ir.async_get(hass).async_get_issue(DOMAIN, "sign_direction_battery") is None


def test_the_text_uses_the_names_the_screen_shows():
    """The button and the section are named as the dashboard names them."""
    import json
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    labels = json.loads((root / "dashboard" / "translations.json").read_text(
        encoding="utf-8"))
    for lang, words in labels.items():
        path = root / "translations" / f"{'zh-Hans' if lang == 'zh' else lang}.json"
        text = json.loads(path.read_text(encoding="utf-8"))["issues"][TOLD]["description"]
        assert text.count(f"**{words['next_flip_sign']}**") == 2, lang
        assert words["next_g_reads"] in text, lang
        # the older sign Repairs that name the button name it the same way
        issues = json.loads(path.read_text(encoding="utf-8"))["issues"]
        for key in (sr._ri.SIGN_LEARNED_UNSURE, sr._ri.SIGN_DECLARED_TURNED):
            older = issues[key]["description"]
            assert f"**{words['next_flip_sign']}**" in older, (lang, key)
            assert words["next_g_reads"] in older, (lang, key)


def test_every_language_has_the_text_with_its_blank():
    import json
    import re
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    files = {"strings": root / "strings.json",
             **{p.stem: p for p in (root / "translations").glob("*.json")}}
    assert len(files) == 17
    titles = {}
    for name, path in files.items():
        issues = json.loads(path.read_text(encoding="utf-8"))["issues"]
        text, sibling = issues[TOLD], issues[sr._ri.SIGN_LEARNED_UNSURE]
        assert re.findall(r"\{(\w+)\}", text["title"]) == ["sensor"], name
        assert re.findall(r"\{(\w+)\}", text["description"]) == ["sensor"], name
        # it ends as its sibling does: when the message goes away
        assert text["description"].split("\n\n")[-1] == (
            sibling["description"].split("\n\n")[-1]), name
        assert text["title"] != sibling["title"], name
        titles[name] = text["title"]
    assert titles["strings"] == titles["en"]
    others = [t for n, t in titles.items() if n not in ("strings", "en")]
    assert len(set(others)) == len(others) and titles["en"] not in others


# ── 3. A small battery ──────────────────────────────────────────────────────

def test_a_small_pack_is_judged_by_the_side_that_moves_100_w(repairs):
    """A plug-in battery that gives the house 60–90 W at night still charges
    with a few hundred watts by day. That side tells its sign."""
    home = _pack(way={"sensor.a": -1})          # shown the wrong way round
    _days(home, 1, standby_w=8.0, rest_w=5.0, charge_w=300.0)
    assert repairs == {"battery": (sr._ri.SIGN_LEARNED_UNSURE, "sensor.a")}


def test_a_small_pack_read_the_right_way_is_never_asked(repairs):
    home = _pack()
    seen = []
    _days(home, 2, standby_w=8.0, rest_w=5.0, charge_w=300.0, seen=seen)
    assert repairs == {} and not any(seen)


def test_a_pack_that_never_moves_100_w_is_not_judged(repairs):
    """The limit, said out loud: under 100 W a battery's flow cannot be told
    from its standby use, so SEM gives no answer, right sign or wrong."""
    for way in (1, -1):
        home = _pack(way={"sensor.a": way})
        seen = []
        _days(home, 2, standby_w=8.0, rest_w=5.0, charge_w=90.0, seen=seen)
        assert not any(seen), way


# ── 4. The rule's two numbers ───────────────────────────────────────────────

def _discharge(strong_s: int, weak_s: int):
    """A discharge of ``strong_s`` seconds at 500 W, then ``weak_s`` seconds
    at 50 W, the 0.01 kWh discharge counter honest about both. What the
    last full step says."""
    samples, kwh, shown = [((0.0, 0.01), -500.0)], 0.0, 0.0
    said = []
    for watts, seconds in ((-500.0, strong_s), (-50.0, weak_s)):
        for _ in range(seconds // 10):
            kwh += -watts * 10.0 / 3.6e6
            step = 0.0
            if kwh - shown >= 0.1:              # one step of 0.1 kWh
                step, shown = 0.1, shown + 0.1
            samples.append(((0.0, step), watts))
    out = _steps(samples)
    said = [v for (deltas, _w), v in zip(samples, out, strict=True) if deltas[1] > 0][1:]
    return said


def test_a_step_needs_four_fifths_of_its_energy_strong():
    """A 0.1 kWh step with 0.082 kWh at 500 W and the rest at 50 W counts
    as a discharge; with 0.078 kWh at 500 W it says nothing."""
    assert HeldDirection.SHARE == 0.8
    assert HeldDirection.for_battery().weakest_w == HeldDirection.STRONG_W == 100.0
    mostly_strong = _discharge(strong_s=590, weak_s=1320)    # 0.0819 + 0.0183
    assert len(mostly_strong) == 1 and mostly_strong[0] < 0.0
    too_weak = _discharge(strong_s=560, weak_s=1620)         # 0.0778 + 0.0225
    assert too_weak == [0.0]


def test_weak_is_told_by_the_average_between_two_reads():
    """Reads of 150 W and 60 W in turn average 105 W: every ten seconds
    moved more than 100 W. Judged read by read, half of them would be
    weak and the step would say nothing."""
    samples, kwh, shown = [((0.0, 0.01), -150.0)], 0.0, 0.0
    for i in range(700):
        watts = -150.0 if i % 2 else -60.0
        kwh += 105.0 * 10.0 / 3.6e6
        step = 0.0
        if kwh - shown >= 0.1:
            step, shown = 0.1, shown + 0.1
        samples.append(((0.0, step), watts))
    out = _steps(samples)
    said = [v for (deltas, _w), v in zip(samples, out, strict=True) if deltas[1] > 0][1:]
    assert said and all(v < 0.0 for v in said)
