"""(#1529) Battery charge pacing is removed.

It capped the battery's charge power through the day (#820) and was off by
default. This file holds what the removal promises:

* nothing of it is left: no module, no option, no flag, no entity, no text;
* an install that still carries its saved options sets up without error,
  and its switch and its sensor leave the entity registry;
* a home that had it on gets its charge-power limit put back once
  (``coordinator/retired_charge_cap.py``), and a home without a record is
  asked once and never written to.
"""
from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path
from types import SimpleNamespace

import pytest
from homeassistant.helpers import entity_registry as er

from custom_components.solar_energy_management.const import DOMAIN
from custom_components.solar_energy_management.coordinator import (
    retired_charge_cap,
)
from custom_components.solar_energy_management.coordinator.coordinator import (
    SEMCoordinator,
)
from custom_components.solar_energy_management.coordinator.retired_charge_cap import (
    RetiredChargeCap, async_put_back_on_unload, owed_from_record,
)

from .test_services_real import _seed_sem_input_sensors

ROOT = Path(__file__).resolve().parent.parent
SWITCH = "battery_charge_pacing_enabled"
SENSOR = "battery_charge_pacing"
LIMIT_OPTION = "battery_charge_power_limit_entity"
GONE_KEYS = (SWITCH, SENSOR, LIMIT_OPTION)
LIMIT = "number.battery_max_charge_power"
HW_MAX = 5000.0


def _read(path: str) -> str:
    return (ROOT / path).read_text(encoding="utf-8")


def _keys(node) -> set:
    """Every key of a JSON tree, at any depth."""
    out: set = set()
    if isinstance(node, dict):
        for key, value in node.items():
            out.add(key)
            out |= _keys(value)
    elif isinstance(node, list):
        for value in node:
            out |= _keys(value)
    return out


# ── nothing of it is left ────────────────────────────────────────────────

def test_the_module_and_its_helper_are_gone():
    assert not (ROOT / "coordinator" / "charge_pacing.py").exists()
    assert not (ROOT / "coordinator" / "soc_grace.py").exists()
    coordinator = _read("coordinator/coordinator.py")
    for name in ("_run_charge_pacing", "_today_pacing_ledger",
                 "ChargePacingWriter", "_charge_pacing_state", SWITCH):
        assert name not in coordinator, name


def test_no_option_flag_or_bound_is_left():
    from custom_components.solar_energy_management.config_flow import (
        OPTIONS_FLOW_OWNED_KEYS,
    )
    from custom_components.solar_energy_management.consts.bounds import BOUNDS
    from custom_components.solar_energy_management.consts.role_lexicon import (
        SEM_CONFIG_KEY_FOR_ROLE,
    )
    from custom_components.solar_energy_management.persisted_flags import (
        PERSISTED_FLAG_DEFAULTS,
    )
    for key in GONE_KEYS:
        assert key not in OPTIONS_FLOW_OWNED_KEYS, key
        assert key not in PERSISTED_FLAG_DEFAULTS, key
        assert key not in BOUNDS, key
        assert key not in SEM_CONFIG_KEY_FOR_ROLE.values(), key
    surface = json.loads(_read("tests/option_surface_baseline.json"))
    assert not {k for k in _keys(surface) if "pacing" in k}
    assert not any(key in json.dumps(surface) for key in GONE_KEYS)
    for path in ("config_flow.py", "consts/core.py", "const.py",
                 "consts/bounds.py", "persisted_flags.py"):
        text = _read(path)
        assert "pacing" not in text.lower(), path
        assert LIMIT_OPTION not in text, path


def test_no_entity_is_left():
    from custom_components.solar_energy_management.coordinator.install_modules import (
        ENTITY_MODULES,
    )
    from custom_components.solar_energy_management.going_away import GOING_AWAY
    from custom_components.solar_energy_management.sensor import SENSOR_TYPES
    from custom_components.solar_energy_management.switch import SWITCH_TYPES
    assert SWITCH not in {d.key for d in SWITCH_TYPES}
    assert SENSOR not in {d.key for d in SENSOR_TYPES}
    assert not [pk for pk in ENTITY_MODULES if "pacing" in pk[1]]
    # gone, not going: the notice has nothing to say about it
    assert not [i.key for i in GOING_AWAY if "pacing" in i.key]
    for path in ("sensor.py", "switch.py", "number.py", "icons.json",
                 "services.yaml", "diagnostics.py"):
        assert "pacing" not in _read(path).lower(), path


def test_no_text_is_left():
    files = [ROOT / "strings.json", *sorted((ROOT / "translations").glob("*.json"))]
    assert len(files) == 17
    for path in files:
        tree = json.loads(path.read_text(encoding="utf-8"))
        assert not (set(GONE_KEYS) & _keys(tree)), path.name
    assert "pacing" not in _read("strings.json").lower()
    assert "pacing" not in _read("translations/en.json").lower()


def test_no_card_text_or_card_code_is_left():
    catalogue = json.loads(_read("dashboard/translations.json"))
    assert len(catalogue) == 16
    for lang, table in catalogue.items():
        left = sorted(k for k in table if "pacing" in k or k in (
            "config_charge_power_limit_entity", "config_help_inverter_ac_limit"))
        assert not left, (lang, left)
    assert not [k for k, v in catalogue["en"].items() if "pacing" in v.lower()]
    for path in sorted((ROOT / "dashboard" / "card" / "src").rglob("*.js")):
        text = path.read_text(encoding="utf-8").replace("letter-spacing", "")
        assert "pacing" not in text.replace("spacing", "").lower(), path.name
        assert LIMIT_OPTION not in text, path.name
    bundle = _read("dashboard/card/dist/sem-cards.js")
    assert "battery_charge_pacing" not in bundle and "pacing_would" not in bundle


def test_the_docs_say_it_is_removed_and_describe_it_nowhere():
    limits = _read("docs/KNOWN_LIMITATIONS.md")
    assert ("Battery charge pacing was removed; an inverter's own charge "
            "limit can do this") in limits
    for name in ("USER_GUIDE.md", "SETUP_GUIDE.md", "QUICK_START.md",
                 "DASHBOARD_GUIDE.md", "README.md"):
        assert "pacing" not in _read(f"docs/{name}").lower(), name
    # the troubleshooting page names it once: in the list of what was removed
    named = [line for line in _read("docs/TROUBLESHOOTING.md").splitlines()
             if "pacing" in line.lower()]
    assert len(named) == 1 and named[0].startswith("| Battery charge pacing |")
    assert "charge_pacing.py" not in _read("docs/ARCHITECTURE.md")


def test_the_inverter_limit_setting_stays_for_the_simulation():
    """Kept on purpose: charge pacing brought ``inverter_ac_limit_w``, and
    the what-if simulation reads it for a larger array."""
    from custom_components.solar_energy_management.consts.bounds import BOUNDS
    assert "inverter_ac_limit_w" in BOUNDS
    assert 'cfg.get("inverter_ac_limit_w")' in _read(
        "analytics/simulation/battery_sim.py")
    assert json.loads(_read("strings.json"))["options"]["step"][
        "battery_scheduler"]["data_description"]["inverter_ac_limit_w"] == (
        "Your inverter's maximum AC output in watts. 0 = not set.")


# ── the put-back, alone ──────────────────────────────────────────────────

class _Refused(Exception):
    """What a cloud or a busy inverter link raises on a write."""


class _Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


class _Store:
    def __init__(self, record=None):
        self.record = record
        self.loads = 0
        self.removes = 0

    async def async_load(self):
        self.loads += 1
        return self.record

    async def async_remove(self):
        self.record = None
        self.removes += 1


class _Hass:
    """A ``number.set_value`` that is taken lands on the state; ``refuse``
    calls are answered with a "no"."""

    def __init__(self, value=1500, unit="W", **attrs):
        self._states: dict = {}
        self.calls: list = []
        self.refuse = 0
        self.data: dict = {}
        if value is not None:
            self.put(LIMIT, value, unit, **attrs)
        self.states = SimpleNamespace(get=self._states.get)
        self.services = SimpleNamespace(async_call=self._call)

    def put(self, entity_id, value, unit="W", **attrs):
        self._states[entity_id] = SimpleNamespace(
            state=str(value),
            attributes={"min": 0, "max": 10000, "step": 1,
                        "unit_of_measurement": unit, **attrs})

    async def _call(self, domain, service, data, blocking=False, **kw):
        self.calls.append((domain, service, dict(data)))
        if self.refuse > 0:
            self.refuse -= 1
            raise _Refused("rate limit")
        self.put(data["entity_id"], data["value"],
                 self._states[data["entity_id"]].attributes["unit_of_measurement"])

    def writes(self):
        return [c[2]["value"] for c in self.calls]


def _record(restore=3000.0, cap=1500.0, entity=LIMIT):
    return {"entity_id": entity, "restore_value": restore, "cap_w": cap,
            "accepted_w": cap, "applied_differs": None}


def _job(record, clock=None):
    store = _Store(record)
    job = RetiredChargeCap(store=store)
    if clock is not None:
        job._clock = clock
    return job, store


def _run(coro):
    return asyncio.run(coro)


def _step(job, hass, **kw):
    kw.setdefault("observer", False)
    return _run(job.step(hass, hw_max_w=HW_MAX, **kw))


class TestWhatARecordOwes:
    def test_the_larger_of_the_old_value_and_full_power(self):
        assert owed_from_record(_record(3000.0), HW_MAX) == (LIMIT, 5000.0, 3000.0)
        assert owed_from_record(_record(8000.0), HW_MAX) == (LIMIT, 8000.0, 8000.0)

    def test_an_old_value_that_is_sems_own_cap_is_no_value(self):
        assert owed_from_record(_record(1500.0, 1500.0), HW_MAX) == (
            LIMIT, 5000.0, None)

    @pytest.mark.parametrize("record", [
        None, "x", {}, {"entity_id": ""}, {"restore_value": 3000.0}])
    def test_no_record_owes_nothing(self, record):
        assert owed_from_record(record, HW_MAX) is None


class TestTheCapGoesBackOnce:
    def test_a_home_that_had_it_on_gets_its_limit_back(self, caplog):
        hass = _Hass(1500)
        job, store = _job(_record())
        with caplog.at_level(logging.INFO, logger=retired_charge_cap.__name__):
            assert _step(job, hass) == "restored"
        assert hass.writes() == [5000.0]
        assert hass.calls[0][:2] == ("number", "set_value")
        assert store.record is None and store.removes == 1
        assert job.done is True
        assert "put back to 5000 W" in caplog.text

    def test_it_never_runs_again(self):
        hass = _Hass(1500)
        job, store = _job(_record())
        _step(job, hass)
        for _ in range(5):
            assert _step(job, hass) is None
        assert hass.writes() == [5000.0] and store.loads == 1
        # the next start finds no record and writes nothing
        again = RetiredChargeCap(store=store)
        assert _step(again, hass) is None
        assert hass.writes() == [5000.0] and again.done is True

    def test_a_home_that_never_had_it_on_is_asked_once_and_never_written(self):
        hass = _Hass(4200)
        job, store = _job(None)
        for _ in range(4):
            assert _step(job, hass) is None
        assert hass.calls == [] and store.loads == 1 and store.removes == 0

    def test_a_coordinator_without_a_store_does_nothing(self):
        job = RetiredChargeCap()
        assert job.done is True
        assert _step(job, _Hass()) is None

    def test_a_limit_in_kilowatts_gets_kilowatts(self):
        hass = _Hass(1.5, unit="kW", max=10, step=0.1)
        job, _store = _job(_record())
        assert _step(job, hass) == "restored"
        assert hass.writes() == [5.0]

    def test_the_value_is_clamped_to_what_the_limit_takes(self):
        hass = _Hass(1500, max=4600)
        job, _store = _job(_record())
        assert _step(job, hass) == "restored"
        assert hass.writes() == [4600.0]


class TestItWritesOnlyWhenSemMayAct:
    def test_observer_writes_nothing_and_keeps_the_record(self):
        hass = _Hass(1500)
        job, store = _job(_record())
        for _ in range(3):
            assert _step(job, hass, observer=True) == "observer"
        assert hass.calls == [] and store.record is not None and store.loads == 0
        # observer off: now it goes back
        assert _step(job, hass) == "restored"
        assert hass.writes() == [5000.0]

    def test_a_yielded_battery_is_left_alone(self):
        hass = _Hass(1500)
        job, store = _job(_record())
        assert _step(job, hass, yielded=True) == "yielded"
        assert hass.calls == [] and store.record is not None


class TestARefusedPutBackGoesOutAgain:
    def test_the_record_stays_and_the_wait_doubles(self, caplog):
        clock = _Clock()
        hass = _Hass(1500)
        hass.refuse = 2
        job, store = _job(_record(), clock)
        with caplog.at_level(logging.WARNING, logger=retired_charge_cap.__name__):
            assert _step(job, hass) == "refused"
        assert store.record is not None and job.done is False
        assert "was not put back to 5000 W" in caplog.text
        assert _step(job, hass) == "waiting"                 # inside the minute
        clock.t += retired_charge_cap.RETRY_S + 1
        assert _step(job, hass) == "refused"                 # second "no"
        clock.t += retired_charge_cap.RETRY_S + 1
        assert _step(job, hass) == "waiting"                 # the wait doubled
        clock.t += retired_charge_cap.RETRY_S
        assert _step(job, hass) == "restored"
        assert len(hass.calls) == 3 and store.record is None

    def test_a_limit_set_by_hand_meanwhile_ends_it(self):
        clock = _Clock()
        hass = _Hass(1500)
        hass.refuse = 99
        job, store = _job(_record(), clock)
        assert _step(job, hass) == "refused"
        hass.put(LIMIT, 5000)                                # set by hand
        assert _step(job, hass) == "waiting"
        clock.t += retired_charge_cap.SEEN_S + 1
        assert _step(job, hass) == "restored"
        assert len(hass.calls) == 1 and store.record is None


@pytest.fixture
def repair(monkeypatch):
    """What the put-back says in Repairs: each raise, and how often it was
    cleared."""
    from custom_components.solar_energy_management.coordinator import (
        repair_issues,
    )
    seen = SimpleNamespace(raised=[], cleared=0)

    def _raise(hass, *, entity_id, target_w, current_w=None):
        seen.raised.append((entity_id, target_w, current_w))

    def _clear(hass):
        seen.cleared += 1

    monkeypatch.setattr(
        repair_issues, "raise_battery_charge_limit_not_put_back", _raise)
    monkeypatch.setattr(
        repair_issues, "clear_battery_charge_limit_not_put_back", _clear)
    return seen


HOUR = retired_charge_cap.REPAIR_AFTER_S


class TestALimitThatCannotBeRead:
    def test_one_still_loading_is_waited_for(self, repair):
        clock = _Clock()
        hass = _Hass(None)                                   # not there yet
        job, store = _job(_record(), clock)
        assert _step(job, hass) == "unreadable"
        clock.t += 120
        hass.put(LIMIT, 1500)
        assert _step(job, hass) == "restored"
        assert hass.writes() == [5000.0] and repair.raised == []

    @pytest.mark.parametrize("state", ["unavailable", None])
    def test_a_day_unreadable_keeps_the_record_and_says_it_once(
            self, state, repair, caplog):
        """Offline for a day, or gone from Home Assistant: the cap may
        still be on, so the record stays and the home is told once."""
        clock = _Clock()
        hass = _Hass(state)
        job, store = _job(_record(), clock)
        assert _step(job, hass) == "unreadable"
        clock.t += HOUR - 1
        assert _step(job, hass) == "unreadable"
        assert repair.raised == []                           # inside the hour
        clock.t += 2
        with caplog.at_level(logging.WARNING, logger=retired_charge_cap.__name__):
            assert _step(job, hass) == "unreadable"
        # the entity, what SEM tries to set, and the cap the record holds
        assert repair.raised == [(LIMIT, 5000.0, 1500.0)]
        assert "set the limit by hand" in caplog.text
        for _ in range(4):
            clock.t += 86400
            assert _step(job, hass) == "unreadable"
        assert len(repair.raised) == 1 and repair.cleared == 0
        assert hass.calls == [] and store.record is not None
        assert job.done is False and store.removes == 0
        # readable again: it goes back, and the record and the Repair go
        hass.put(LIMIT, 1500)
        assert _step(job, hass) == "restored"
        assert hass.writes() == [5000.0]
        assert store.record is None and repair.cleared == 1
        assert _step(job, hass) is None

    def test_the_next_start_tries_again(self, repair):
        clock = _Clock()
        hass = _Hass("unavailable")
        job, store = _job(_record(), clock)
        _step(job, hass)
        clock.t += 2 * 86400
        assert _step(job, hass) == "unreadable"
        again = RetiredChargeCap(store=store)                # a restart
        hass.put(LIMIT, 1500)
        assert _step(again, hass) == "restored"
        assert hass.writes() == [5000.0] and store.record is None

    def test_a_record_without_a_cap_names_no_value(self, repair):
        clock = _Clock()
        hass = _Hass("unavailable")
        job, _store = _job(_record(cap=None), clock)
        _step(job, hass)
        clock.t += HOUR + 1
        _step(job, hass)
        assert repair.raised == [(LIMIT, 5000.0, None)]


class TestARefusalThatLasts:
    def test_an_hour_of_refusals_is_said_once_with_the_reading(self, repair):
        clock = _Clock()
        hass = _Hass(1500)
        hass.refuse = 10 ** 6
        job, store = _job(_record(), clock)
        assert _step(job, hass) == "refused"
        for _ in range(12):
            clock.t += retired_charge_cap.RETRY_MAX_S + 1
            assert _step(job, hass) in ("refused", "waiting")
        assert repair.raised == [(LIMIT, 5000.0, 1500.0)]
        assert store.record is not None and job.done is False

    def test_the_users_value_seen_back_clears_it(self, repair):
        clock = _Clock()
        hass = _Hass(1500)
        hass.refuse = 10 ** 6
        job, store = _job(_record(), clock)
        _step(job, hass)
        clock.t += HOUR + 1
        _step(job, hass)
        assert len(repair.raised) == 1 and repair.cleared == 0
        hass.put(LIMIT, 3000)                    # the value held before the cap
        _step(job, hass)
        clock.t += retired_charge_cap.SEEN_S + 1
        writes = len(hass.calls)
        assert _step(job, hass) == "restored"
        assert len(hass.calls) == writes
        assert store.record is None and repair.cleared == 1


class TestNothingIsSaidOrWrittenWithoutCause:
    def test_no_record_writes_nothing_ever(self, repair):
        clock = _Clock()
        hass = _Hass(1500)
        job, store = _job(None, clock)
        for _ in range(5):
            clock.t += 86400
            assert _step(job, hass) is None
        assert hass.calls == [] and store.removes == 0 and store.loads == 1
        assert repair.raised == [] and repair.cleared == 0

    def test_watch_only_writes_nothing_and_says_nothing(self, repair):
        clock = _Clock()
        hass = _Hass(1500)
        job, store = _job(_record(), clock)
        for _ in range(5):
            clock.t += HOUR
            assert _step(job, hass, observer=True) == "observer"
        assert hass.calls == [] and repair.raised == []
        assert store.record is not None and store.loads == 0

    def test_the_hour_counts_only_while_sem_may_act(self, repair):
        clock = _Clock()
        hass = _Hass("unavailable")
        job, _store = _job(_record(), clock)
        assert _step(job, hass) == "unreadable"
        clock.t += 2 * HOUR
        assert _step(job, hass, observer=True) == "observer"
        assert _step(job, hass) == "unreadable"
        assert repair.raised == []


class TestFullChargePower:
    """No full charge power configured: the limit's own maximum, not a
    fixed 5000 W."""

    def test_the_limits_own_maximum_is_used(self):
        hass = _Hass(1500, max=8000)
        job, _store = _job(_record(restore=None))
        assert _run(job.step(hass, hw_max_w=None, observer=False)) == "restored"
        assert hass.writes() == [8000.0]

    def test_in_the_limits_unit(self):
        hass = _Hass(1.5, unit="kW", max=3.6, step=0.1)
        job, _store = _job(_record(restore=None))
        assert _run(job.step(hass, hw_max_w=None, observer=False)) == "restored"
        assert hass.writes() == [3.6]

    def test_a_configured_power_wins(self):
        hass = _Hass(1500, max=8000)
        job, _store = _job(_record(restore=None))
        assert _run(job.step(hass, hw_max_w=4600, observer=False)) == "restored"
        assert hass.writes() == [4600.0]

    def test_a_limit_that_names_no_maximum_gets_the_default(self):
        full = retired_charge_cap.full_power_w
        hass = _Hass(1500)
        hass._states[LIMIT].attributes.pop("max")
        assert full(hass, LIMIT, None) == retired_charge_cap.DEFAULT_FULL_POWER_W
        assert full(hass, LIMIT, 0) == retired_charge_cap.DEFAULT_FULL_POWER_W
        assert full(None, "", None) == retired_charge_cap.DEFAULT_FULL_POWER_W

    def test_the_unload_uses_it_too(self):
        hass = _Hass(1500, max=8000)
        job, store = _job(_record(restore=None))
        assert _run(job.pending(None, hass)) == (LIMIT, 8000.0, store)

    def test_the_coordinator_hands_on_what_is_configured(self):
        store = _Store(_record(restore=None))
        fake, hass = _coordinator(store)
        fake.config = {"battery_max_charge_power_w": None}
        hass.put(LIMIT, 1500, max=7000)
        _run(SEMCoordinator._put_back_retired_charge_cap(fake))
        assert hass.writes() == [7000.0]


class TestTheRepair:
    """The helper itself, against Home Assistant's issue registry."""

    @pytest.mark.asyncio
    async def test_one_issue_raised_and_cleared(self, hass):
        from homeassistant.helpers import issue_registry as ir

        from custom_components.solar_energy_management.coordinator import (
            repair_issues,
        )
        key = "battery_charge_limit_not_put_back"
        repair_issues.raise_battery_charge_limit_not_put_back(
            hass, entity_id=LIMIT, target_w=5000.0, current_w=1500.0)
        repair_issues.raise_battery_charge_limit_not_put_back(
            hass, entity_id=LIMIT, target_w=5000.0, current_w=1500.0)
        registry = ir.async_get(hass)
        issue = registry.async_get_issue(DOMAIN, key)
        assert issue is not None and issue.translation_key == key
        assert issue.translation_placeholders == {
            "entity": LIMIT, "target": "5000", "current": "1500"}
        assert "#the-batterys-charge-limit-was-not-put-back" in issue.learn_more_url
        assert len([i for i in registry.issues if i[1] == key]) == 1
        repair_issues.raise_battery_charge_limit_not_put_back(
            hass, entity_id=LIMIT, target_w=5000.0)
        issue = registry.async_get_issue(DOMAIN, key)
        assert issue.translation_key == key + "_unread"
        assert "current" not in issue.translation_placeholders
        repair_issues.clear_battery_charge_limit_not_put_back(hass)
        assert registry.async_get_issue(DOMAIN, key) is None

    def test_every_language_has_both_texts_with_their_values(self):
        files = [ROOT / "strings.json",
                 *sorted((ROOT / "translations").glob("*.json"))]
        assert len(files) == 17
        for path in files:
            issues = json.loads(path.read_text(encoding="utf-8"))["issues"]
            known = issues["battery_charge_limit_not_put_back"]
            unread = issues["battery_charge_limit_not_put_back_unread"]
            for text in (known["description"], unread["description"]):
                assert "{entity}" in text and "{target}" in text, path.name
            assert "{current}" in known["description"], path.name
            assert "{current}" not in unread["description"], path.name
            assert known["title"] == unread["title"], path.name


class TestAnEntryThatGoesAway:
    def test_a_cap_still_owed_is_handed_back_on_disable(self):
        hass = _Hass(1500)
        job, store = _job(_record())
        held = _run(job.pending(HW_MAX))                     # no cycle asked yet
        assert held == (LIMIT, 5000.0, store)
        said = _run(async_put_back_on_unload(hass, held, "disabled"))
        assert said == f"charge limit {LIMIT} restored to 5000 W (disabled)"
        assert hass.writes() == [5000.0] and store.record is None

    def test_nothing_is_owed_after_the_put_back(self):
        hass = _Hass(1500)
        job, _store = _job(_record())
        _step(job, hass)
        assert _run(job.pending(HW_MAX)) is None

    def test_a_no_keeps_the_record_and_never_raises(self, caplog):
        hass = _Hass(1500)
        hass.refuse = 1
        job, store = _job(_record())
        held = _run(job.pending(HW_MAX))
        with caplog.at_level(logging.WARNING, logger=retired_charge_cap.__name__):
            assert _run(async_put_back_on_unload(hass, held, "disabled")) is None
        assert store.record is not None and "NOT put back" in caplog.text

    @pytest.mark.parametrize("held", [None, (), "x", object()])
    def test_anything_else_is_nothing(self, held):
        assert _run(async_put_back_on_unload(_Hass(), held, "disabled")) is None


async def _unload(disabled: bool):
    """``async_unload_entry`` with a cap still owed (no cycle has asked)."""
    from unittest.mock import AsyncMock, MagicMock, patch

    import custom_components.solar_energy_management as sem
    wire = _Hass(1500)
    store = _Store(_record())
    job = RetiredChargeCap(store=store)
    coord = MagicMock()
    coord._observer_mode = True          # an observer-only lifetime (#820)
    coord.config = {"battery_max_charge_power_w": HW_MAX}
    coord._retired_charge_cap_job = lambda: job
    coord._load_manager.async_shutdown = AsyncMock()
    coord._shed_orphans.async_shutdown = AsyncMock()
    coord.async_release_export_guard = AsyncMock(return_value=None)
    coord.export_release_recipes = MagicMock(return_value=[])
    coord._ev_devices = {}
    hass = MagicMock()
    hass.data = {}
    hass.states = wire.states
    hass.services = wire.services
    hass.config_entries.async_unload_platforms = AsyncMock(return_value=True)
    entry = MagicMock(entry_id="e1", disabled_by="user" if disabled else None,
                      runtime_data=coord)
    base = "custom_components.solar_energy_management"
    sem._PENDING_CHARGE_CAP_PUT_BACK.pop("e1", None)
    with patch(f"{base}.coordinator.battery_adapters.base."
               "async_release_batteries_on_unload", AsyncMock(return_value={})), \
            patch(f"{base}._async_end_store", AsyncMock()), \
            patch(f"{base}._async_say_the_park_is_unpaid", AsyncMock()):
        try:
            await sem.async_unload_entry(hass, entry)
        except Exception:  # noqa: BLE001 — only the hand-back matters here
            pass
    parked = sem._PENDING_CHARGE_CAP_PUT_BACK.pop("e1", None)
    return wire, store, parked


@pytest.mark.asyncio
class TestTheUnloadHook:
    async def test_a_disabled_entry_hands_the_limit_back_now(self):
        wire, store, parked = await _unload(disabled=True)
        assert wire.writes() == [5000.0]
        assert store.record is None and parked is None

    async def test_a_reload_writes_nothing_and_parks_it_for_a_removal(self):
        wire, store, parked = await _unload(disabled=False)
        assert wire.calls == [] and store.record is not None
        assert parked == (LIMIT, 5000.0, store)


# ── the coordinator's hook ───────────────────────────────────────────────

def _coordinator(store, *, observer=False, yielding=False, config=None):
    hass = _Hass(1500)
    fake = SimpleNamespace(
        hass=hass, _observer_mode=observer,
        config={"battery_max_charge_power_w": HW_MAX, **(config or {})},
        external_yielding=lambda key: yielding and key == "battery",
        _retired_charge_cap_store=lambda: store)
    fake._retired_charge_cap_job = (
        lambda: SEMCoordinator._retired_charge_cap_job(fake))
    return fake, hass


class TestTheCoordinatorRunsItEveryCycleUntilDone:
    def test_one_write_over_many_cycles(self):
        store = _Store(_record())
        fake, hass = _coordinator(store)
        for _ in range(4):
            _run(SEMCoordinator._put_back_retired_charge_cap(fake))
        assert hass.writes() == [5000.0] and store.loads == 1

    def test_the_old_options_change_nothing(self):
        """The saved pacing keys are read by nothing: on or off, set or
        not, the same single put-back and nothing else."""
        for config in ({SWITCH: True, LIMIT_OPTION: "number.somewhere_else"},
                       {SWITCH: False}, {}):
            store = _Store(_record())
            fake, hass = _coordinator(store, config=config)
            _run(SEMCoordinator._put_back_retired_charge_cap(fake))
            assert hass.calls == [
                ("number", "set_value", {"entity_id": LIMIT, "value": 5000.0})]

    def test_no_record_no_write_whatever_the_old_options_say(self):
        store = _Store(None)
        fake, hass = _coordinator(
            store, config={SWITCH: True, LIMIT_OPTION: LIMIT})
        for _ in range(3):
            _run(SEMCoordinator._put_back_retired_charge_cap(fake))
        assert hass.calls == []

    def test_observer_and_yield_reach_the_job(self):
        for kw in ({"observer": True}, {"yielding": True}):
            store = _Store(_record())
            fake, hass = _coordinator(store, **kw)
            _run(SEMCoordinator._put_back_retired_charge_cap(fake))
            assert hass.calls == [] and store.record is not None

    def test_the_cycle_calls_it_and_the_pacer_is_not_called(self):
        from .ast_contracts import call_sites, symbol_reference_files
        assert [path for path, _line, _kw in call_sites(
            "_put_back_retired_charge_cap")] == ["coordinator/coordinator.py"]
        for gone in ("_run_charge_pacing", "_today_pacing_ledger",
                     "_charge_pacing_writer", "paced_charge_cap_w"):
            assert symbol_reference_files(gone) == [], gone


# ── an old install, against Home Assistant ───────────────────────────────

OLD_OPTIONS = {
    SWITCH: True,
    LIMIT_OPTION: LIMIT,
    "inverter_ac_limit_w": 10000,
}


def _seed_ghosts(hass, entry) -> dict:
    registry = er.async_get(hass)
    return {
        "switch": registry.async_get_or_create(
            "switch", DOMAIN, f"{entry.entry_id}_{SWITCH}",
            config_entry=entry, suggested_object_id=f"sem_{SWITCH}").entity_id,
        "sensor": registry.async_get_or_create(
            "sensor", DOMAIN, f"{entry.entry_id}_{SENSOR}",
            config_entry=entry, suggested_object_id=f"sem_{SENSOR}").entity_id,
    }


@pytest.mark.asyncio
async def test_an_old_install_sets_up_and_its_ghost_entities_go(
        sem_real_hass, sem_config_entry, hass_storage, caplog):
    hass = sem_real_hass
    hass.states.async_set(LIMIT, "1500", {
        "min": 0, "max": 10000, "step": 100, "unit_of_measurement": "W"})
    writes: list = []

    async def _set_value(call):
        writes.append(dict(call.data))
        hass.states.async_set(LIMIT, str(call.data["value"]), {
            "min": 0, "max": 10000, "step": 100, "unit_of_measurement": "W"})

    hass.services.async_register("number", "set_value", _set_value)
    _seed_sem_input_sensors(hass)
    sem_config_entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(sem_config_entry, options={
        **sem_config_entry.options, **OLD_OPTIONS, "observer_mode": False,
        "battery_max_charge_power_w": 5000})
    ghosts = _seed_ghosts(hass, sem_config_entry)
    key = retired_charge_cap.STORE_KEY_FORMAT.format(
        entry_id=sem_config_entry.entry_id)
    hass_storage[key] = {"version": 1, "minor_version": 1, "key": key,
                         "data": _record()}

    with caplog.at_level(logging.WARNING, logger="custom_components.solar_energy_management"):
        assert await hass.config_entries.async_setup(sem_config_entry.entry_id)
        await hass.async_block_till_done()

    # the saved keys are still there, and nothing minded them
    assert sem_config_entry.options[SWITCH] is True
    assert not [r.getMessage() for r in caplog.records
                if r.levelno >= logging.WARNING and "pacing" in r.getMessage().lower()]
    assert not [r.getMessage() for r in caplog.records
                if r.levelno >= logging.ERROR and DOMAIN in r.name]
    # the ghost entities are gone, and nothing new carries their names
    registry = er.async_get(hass)
    for entity_id in ghosts.values():
        assert registry.async_get(entity_id) is None, entity_id
    assert not [e.entity_id for e in er.async_entries_for_config_entry(
        registry, sem_config_entry.entry_id) if "pacing" in e.unique_id]
    coordinator = sem_config_entry.runtime_data
    assert "charge_pacing" not in coordinator.data
    assert "battery_charge_pacing" not in coordinator.data

    # the cap it left is put back, once
    assert writes == [{"entity_id": LIMIT, "value": 5000.0}]
    assert key not in hass_storage
    await coordinator.async_refresh()
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert writes == [{"entity_id": LIMIT, "value": 5000.0}]


@pytest.mark.asyncio
async def test_an_install_without_a_record_writes_nothing(
        sem_real_hass, sem_config_entry, hass_storage):
    hass = sem_real_hass
    hass.states.async_set(LIMIT, "4200", {
        "min": 0, "max": 10000, "step": 100, "unit_of_measurement": "W"})
    writes: list = []

    async def _set_value(call):
        writes.append(dict(call.data))

    hass.services.async_register("number", "set_value", _set_value)
    _seed_sem_input_sensors(hass)
    sem_config_entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(sem_config_entry, options={
        **sem_config_entry.options, **OLD_OPTIONS, "observer_mode": False})

    assert await hass.config_entries.async_setup(sem_config_entry.entry_id)
    await hass.async_block_till_done()
    await sem_config_entry.runtime_data.async_refresh()
    await hass.async_block_till_done()

    assert [w for w in writes if w.get("entity_id") == LIMIT] == []
    assert hass.states.get(LIMIT).state == "4200"
