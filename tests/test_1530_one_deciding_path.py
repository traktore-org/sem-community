"""#1530 — one deciding path for a charger.

The fleet state name (``sensor.sem_charging_state``) used to be read back
as a gate: "night charging active" or "waiting for cheap" decided whether
a charger got its night target and its night plan, and whether a charger
in Sun or Off mode was left out of the loop. A name made for the screen
was an input of ``decide()``.

The gate is now its own input, ``NightLane`` (``ev_night_targets``), read
once per cycle; the state name is said from it. No command may change:

* ``fixtures/1530_charger_cycle_table.txt``: the real cycle over a wide
  grid of houses, as the code before #1530 ran it (what ``decide()`` was
  given, what it decided, what reached the charger, every service call,
  the states and reasons shown). The code now must give the same.
* ``fixtures/1530_fleet_state_table.json``: the state name the old state
  machine gave over runs of four cycles. The night lane is open exactly
  where that name was one of the two the loop used to ask for.

A wanted change to a charger decision changes these tables: write them
again with ``SEM_1530_WRITE=<folder>`` and read the difference.
"""
from __future__ import annotations

import ast
import hashlib
import json
import os
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from custom_components.solar_energy_management.consts.states import (
    ChargingState as CS,
)

from . import charger_cycle_table as table

FIXTURES = Path(__file__).resolve().parent / "fixtures"
CYCLES = FIXTURES / "1530_charger_cycle_table.txt"
STATES = FIXTURES / "1530_fleet_state_table.json"
PARTS = 8
#: every row with ``SEM_1530_FULL=1``; else one row in four
FULL = bool(os.environ.get("SEM_1530_FULL")) or bool(os.environ.get("SEM_1530_WRITE"))


def _short(text: str) -> str:
    return hashlib.sha1(text.encode()).hexdigest()[:8]


def _in_sample(key: str) -> bool:
    return FULL or int(_short(key), 16) % 4 == 0


def _golden_cycles() -> dict:
    return dict(line.split() for line in CYCLES.read_text().splitlines())


def _golden_states() -> dict:
    """``{short key: [state name per cycle]}``; one letter per name."""
    data = json.loads(STATES.read_text())
    return {key: [data["names"][int(c, 36)] for c in code]
            for key, code in data["runs"].items()}


def _out_dir() -> Path:
    if not os.environ.get("SEM_1530_WRITE"):
        pytest.skip("set SEM_1530_WRITE=<folder> to write the tables")
    out = Path(os.environ["SEM_1530_WRITE"])
    out.mkdir(parents=True, exist_ok=True)
    return out


def test_write_the_cycle_table():
    """Not a check: writes the table from the code as it is."""
    out = _out_dir()
    (out / CYCLES.name).write_text("".join(
        f"{_short(key)} {digest[:8]}\n"
        for key, digest in table.build_table().items()))


def test_write_the_state_table():
    """Not a check: writes the table from the code as it is."""
    out = _out_dir()
    runs = table.state_names()
    names = sorted({n for run in runs.values() for n in run})
    digits = "0123456789abcdefghijklmnopqrstuvwxyz"
    (out / STATES.name).write_text(json.dumps({
        "names": names,
        "runs": {_short(key): "".join(digits[names.index(n)] for n in run)
                 for key, run in sorted(runs.items())},
    }, indent=0) + "\n")


@pytest.mark.parametrize("part", range(PARTS))
def test_the_cycle_sends_what_it_sent_before(part):
    """Old against new, the whole cycle: same inputs to ``decide()``,
    same decisions, same commands, same states and reasons."""
    import freezegun

    golden = _golden_cycles()
    rows = table.rows()
    assert len(golden) == len(rows) == len({table.key_of(r) for r in rows})
    changed, ran = [], 0
    with freezegun.freeze_time(table.CLOCK_START) as clock:
        for i, row in enumerate(rows):
            key = table.key_of(row)
            if i % PARTS != part or not _in_sample(key):
                continue
            ran += 1
            if table.digest(table.run(row, clock))[:8] != golden[_short(key)]:
                changed.append(key)
    assert ran > 50, "the sample ran almost nothing"
    assert not changed, (
        f"{len(changed)} of {ran} rows differ from the code before #1530, "
        f"first: {changed[:5]}")


def test_the_night_lane_is_open_where_the_state_said_so():
    """Old against new, the gate alone. The loop used to ask the state
    name for "night charging active" or "waiting for cheap"; it asks
    ``NightLane.open`` now. Over every run of four cycles the two agree,
    and the state machine still gives the same name: handed the lane as
    the cycle does, and on its own."""
    from custom_components.solar_energy_management.coordinator.charging_control import (
        ChargingStateMachine,
    )
    from custom_components.solar_energy_management.coordinator.ev_night_targets import (
        NightModeVote,
        read_night_lane,
    )

    golden = _golden_states()
    runs = table.state_runs()
    assert len(golden) == len(runs)
    open_names = (CS.NIGHT_CHARGING_ACTIVE, CS.TARIFF_WAITING_FOR_CHEAP)
    cycles = opened = 0
    for key, steps in runs:
        config = table.state_config(steps[0])
        hass, vote = MagicMock(), NightModeVote()
        shown = ChargingStateMachine(hass, config, MagicMock())
        for step, old in zip(steps, golden[_short(key)], strict=True):
            config["ev_chargers"] = table.state_config(step)["ev_chargers"]
            ctx = table.state_context(step)
            lane = read_night_lane(
                night=step[0], context=ctx, vote=vote, config=config, hass=hass)
            assert lane.open == (old in open_names), (key, step, old)
            assert str(shown.update_state(ctx, lane)) == old, (key, step)
            cycles += 1
            opened += lane.open
    assert cycles > 3000 and 0 < opened < cycles
    assert {_short(k): v for k, v in table.state_names().items()} == golden   # on its own


def _cycle():
    from custom_components.solar_energy_management.coordinator.coordinator import (
        SEMCoordinator,
    )
    import inspect
    import textwrap
    return ast.parse(textwrap.dedent(
        inspect.getsource(SEMCoordinator._async_update_data)))


def test_no_decision_reads_the_state_name():
    """The cycle never asks the fleet state name for a night state: every
    such test is on ``night_lane``. (The name is still handed to the
    code that says the per-charger state names.)"""
    tree = _cycle()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Compare):
            continue
        names = {n.id for n in ast.walk(node) if isinstance(n, ast.Name)}
        attrs = {n.attr for n in ast.walk(node) if isinstance(n, ast.Attribute)}
        assert not ("charging_state" in names and attrs & {
            "NIGHT_CHARGING_ACTIVE", "TARIFF_WAITING_FOR_CHEAP"}), (
            f"line {node.lineno}: the fleet state name gates a decision "
            "again; ask night_lane.open")
    opens = [n for n in ast.walk(tree) if isinstance(n, ast.Attribute)
             and n.attr == "open" and isinstance(n.value, ast.Name)
             and n.value.id == "night_lane"]
    assert len(opens) >= 3     # the targets, the mode gate, the night plan


def test_the_cycle_reads_the_lane_once_and_hands_it_on():
    """One read per cycle: a second read would move the two-cycle vote
    twice. The state machine gets that same lane."""
    tree = _cycle()
    reads = [n for n in ast.walk(tree) if isinstance(n, ast.Call)
             and isinstance(n.func, ast.Attribute)
             and n.func.attr == "_read_night_lane"]
    assert len(reads) == 1
    updates = [n for n in ast.walk(tree) if isinstance(n, ast.Call)
               and isinstance(n.func, ast.Attribute)
               and n.func.attr == "update_state"]
    assert len(updates) == 1
    assert [getattr(a, "id", None) for a in updates[0].args] == [
        "charging_context", "night_lane"]
