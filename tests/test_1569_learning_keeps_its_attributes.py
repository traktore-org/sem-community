"""#1569 round 3 — the forecast day count never reached the card.

@bjasiewicz's card read "Tomorrow · Solcast — learning: 0 of 7 days" for
days, before and after the beta.24 fix. The same card showed "Last 7 days
−58 %", which needs at least 3 settled days in the same forecast ledger.
So the ledger had days; the card did not get the count.

The card reads the count (``forecast_days_d1``) and the battery plan's
phase, nights and sale window from the attributes of
``sensor.sem_battery_spendable_kwh``. While the battery plan is still
learning (5 nights), SEM publishes that sensor as None on purpose: no
number yet (#925). The sensor base turned every None into UNAVAILABLE, and
Home Assistant writes no attributes for an unavailable entity. So for the
whole learning week — the week a new user looks — every one of them was
gone, and the card printed its fallback: 0.

Now a None that means "not measured yet" is unknown: the state says "no
number yet" and the attributes stay. A dark source still makes a measured
number unavailable (#818), as before.
"""
from __future__ import annotations

import pathlib
import re
from unittest.mock import MagicMock, patch

import pytest

from custom_components.solar_energy_management.tests import ha_plugin
from custom_components.solar_energy_management.consts.core import (
    SENSOR_DARK_READ_GRACE_S,
)
from custom_components.solar_energy_management.sensor import (
    _HELD_TEXT_KEY,
    _NONE_IS_UNKNOWN,
    SENSOR_TYPES,
    SEMSolarSensor,
)
from homeassistant.components.sensor import SensorDeviceClass

ROOT = pathlib.Path(__file__).resolve().parents[1]
SPEND = "sensor.sem_battery_spendable_kwh"

#: What the coordinator publishes for a battery still learning: the budget
#: is None (#925), the evidence beside it is real. The keys are the ones
#: ``coordinator.py`` writes into its result.
LEARNING = {
    "battery_spendable_kwh": None,
    "planning_phase": "learning",
    "planning_nights_sealed": 2,
    "planning_nights_required": 5,
    "forecast_days_d1": 3,
    "forecast_days_d2": 2,
    "forecast_days_required": 7,
    "forecast_d1_available": True,
    "forecast_d2_available": True,
    "battery_sell_state": "selling",
    "battery_measured_capacity_kwh": None,
    "battery_dynamic_floor_pct": None,
}


def _desc(key):
    return next(d for d in SENSOR_TYPES if d.key == key)


def _coordinator(data):
    from custom_components.solar_energy_management.coordinator import (
        SEMCoordinator,
    )
    with patch.object(SEMCoordinator, "__init__", return_value=None):
        c = SEMCoordinator.__new__(SEMCoordinator)
    c.hass = MagicMock()
    c.hass.config.currency = "EUR"
    c.config = {}
    c.data = dict(data)
    c.last_update_success = True
    c.async_add_listener = lambda *a, **k: (lambda: None)
    return c


def _sensor(key, data, now=1000.0):
    s = SEMSolarSensor(coordinator=_coordinator(data), description=_desc(key),
                       entry_id="e")
    s._now_monotonic = lambda: now
    return s


# ── the stand-in: the real sensor, written through Home Assistant ──────────

needs_ha = pytest.mark.skipif(ha_plugin.SPEC is None,
                              reason="no Home Assistant test plugin installed")


async def _written(hass, sensor):
    platform = ha_plugin.MockEntityPlatform(hass, domain="sensor",
                                            platform_name="sem_test")
    await platform.async_add_entities([sensor])
    await hass.async_block_till_done()
    return hass.states.get(sensor.entity_id)


@needs_ha
async def test_the_learning_week_keeps_the_count_on_the_entity(hass):
    """The reporter's week: the budget is None, the ledger has 3 days."""
    st = await _written(hass, _sensor("battery_spendable_kwh", LEARNING))
    assert st is not None
    assert st.state == "unknown", "no number yet is unknown, not unavailable"
    a = st.attributes
    assert a.get("forecast_days_d1") == 3, "the card read 0 here"
    assert a.get("forecast_days_d2") == 2
    assert a.get("forecast_days_required") == 7
    assert a.get("phase") == "learning"
    assert a.get("nights_sealed") == 2
    assert a.get("battery_sell_state") == "selling"


@needs_ha
async def test_twin_a_measured_budget_shows_its_number_and_attributes(hass):
    data = dict(LEARNING, battery_spendable_kwh=4.2, planning_phase="spending",
                planning_nights_sealed=6)
    st = await _written(hass, _sensor("battery_spendable_kwh", data))
    assert float(st.state) == 4.2
    assert st.attributes.get("phase") == "spending"
    assert st.attributes.get("forecast_days_d1") == 3


@needs_ha
async def test_twin_a_dark_measurement_is_still_unavailable(hass):
    """#818 stays: a power SEM cannot read is out, not 'not yet'."""
    st = await _written(hass, _sensor("home_consumption_power",
                                      {"home_consumption_power": None}))
    assert st.state == "unavailable"


@needs_ha
async def test_the_floor_beside_it_is_unknown_too(hass):
    st = await _written(hass, _sensor("battery_dynamic_floor_pct", LEARNING))
    assert st.state == "unknown"


@needs_ha
async def test_a_home_without_a_battery_gets_the_count_on_the_trust_sensor(hass):
    """No battery, no budget sensor: the horizon's own sensor carries it."""
    data = dict(LEARNING, forecast_trust_d1=None, forecast_trust_d2=None,
                forecast_d1_state="present")
    st = await _written(hass, _sensor("forecast_trust_d1", data))
    assert st.state == "unknown"
    assert st.attributes.get("days") == 3
    assert st.attributes.get("days_required") == 7
    assert st.attributes.get("horizon_available") is True
    st2 = await _written(hass, _sensor("forecast_trust_d2", data))
    assert st2.attributes.get("days") == 2


@needs_ha
async def test_the_cost_of_heat_keeps_its_cop_while_the_price_is_unread(hass):
    data = {"heat_pump_cost_of_heat": None, "heat_pump_cop": 3.4,
            "heat_pump_cop_source": "curve", "heat_pump_cop_outdoor_c": 6.0}
    st = await _written(hass, _sensor("heat_pump_cost_of_heat", data))
    assert st.state == "unknown"
    assert st.attributes.get("cop_used") == 3.4
    assert st.attributes.get("outdoor_c") == 6.0


def test_a_budget_that_goes_back_to_learning_is_unknown_after_the_grace():
    data = dict(LEARNING, battery_spendable_kwh=4.2, planning_phase="spending")
    s = _sensor("battery_spendable_kwh", data)
    assert s.native_value == 4.2
    s.coordinator.data = dict(LEARNING)
    s._now_monotonic = lambda: 1000.0 + SENSOR_DARK_READ_GRACE_S + 1
    s._update_from_coordinator()
    assert s.native_value is None
    assert s.available is True
    assert s.extra_state_attributes.get("forecast_days_d1") == 3


# ── the coordinator's "not yet" is the sensor's "not yet" ──────────────────

def test_every_key_published_none_while_learning_is_a_not_yet_key():
    """The coordinator blanks a figure while the plan learns
    (``None if … planning_phase … == "learning"``). Each such key must be
    one the sensor shows as unknown, or its attributes vanish again."""
    src = (ROOT / "coordinator" / "coordinator.py").read_text(encoding="utf-8")
    gated = set(re.findall(
        r'result\["([a-z0-9_]+)"\]\s*=\s*\(\s*None if _pe\.get\("planning_phase"\)'
        r'\s*==\s*"learning"', src))
    assert "battery_spendable_kwh" in gated, "the scan found no gate"
    assert gated <= set(_NONE_IS_UNKNOWN), sorted(gated - set(_NONE_IS_UNKNOWN))


# ── every entity a card reads attributes from keeps them ───────────────────

#: Card-read SEM sensors whose value is never None, or whose None is a dark
#: source on purpose. Each with its reason. A new one fails until decided.
_DECIDED = {
    "battery_measured_capacity_kwh": "read by its state only (battery-size.js)",
    "battery_power": "a power: out when its source is dark (#818)",
    "battery_soc": "a level: out when its source is dark (#818)",
    "battery_status": "held text: stays, then unknown (#1197)",
    "charging_state": "always a word",
    "charging_strategy": "always a word",
    "controllable_devices_count": "always a count",
    "daily_co2_avoided": "a float, 0.0 by default (types.py)",
    "diag_charger_control": "always a word",
    "diag_ed_config": "always a word",
    "diag_version": "always the version",
    "energy_plan": "'pending' when there is no plan (#638)",
    "load_management_status": "always a word",
    "night_start_time": "read by its state only",
    "pv_health": "enum: unknown, not unavailable (#1022)",
    "solar_power": "a power: out when its source is dark (#818)",
    "target_peak_limit": "keeps the saved number while uncapped (#1055)",
    "tariff_current_import_rate": "a price SEM cannot read is out (#1487)",
    "tariff_price_level": "read by its state only",
}


def _card_attribute_reads():
    """SEM sensor keys whose ATTRIBUTES a card reads: a line that reads
    attributes and names the entity, by literal id, by ``S + 'key'``, by a
    constant, or by a variable taken from ``states[...]``."""
    found = {}
    for p in sorted((ROOT / "dashboard" / "card" / "src").rglob("*.js")):
        src = p.read_text(encoding="utf-8")
        consts = dict(re.findall(
            r"const\s+([A-Z][A-Z0-9_]*)\s*=\s*'sensor\.sem_([a-z0-9_]+)'", src))
        holders = dict(re.findall(
            r"(?:const|let)\s+([A-Za-z_]\w*)\s*=\s*[\w.?]*states\??\.?"
            r"\[\s*'sensor\.sem_([a-z0-9_]+)'\s*\]", src))
        has_s = re.search(r"const S\s*=\s*'sensor\.sem_'", src) is not None
        # a whole state object, fetched to hand to a helper that may read
        # its attributes (heat-pump-cost.js ``heatCostNow``)
        for key in re.findall(
                r"states\??\.?\[\s*'sensor\.sem_([a-z0-9_]+)'\s*\]", src):
            found.setdefault(key, set()).add(p.name)
        for line in src.splitlines():
            if "attributes" not in line and "_attrs(" not in line:
                continue
            keys = set(re.findall(r"'sensor\.sem_([a-z0-9_]+)'", line))
            if has_s:
                keys |= set(re.findall(r"\bS\s*\+\s*'([a-z0-9_]+)'", line))
            for name, key in list(consts.items()) + list(holders.items()):
                if re.search(rf"\b{re.escape(name)}\b", line):
                    keys.add(key)
            for key in keys:
                found.setdefault(key, set()).add(p.name)
    return found


def _keeps_attributes(key):
    desc = next((d for d in SENSOR_TYPES if d.key == key), None)
    if desc is None:
        return False
    return (key in _NONE_IS_UNKNOWN
            or desc.device_class in (SensorDeviceClass.TIMESTAMP,
                                     SensorDeviceClass.ENUM)
            or _HELD_TEXT_KEY.fullmatch(key) is not None)


def test_the_scan_sees_the_reported_reader():
    found = _card_attribute_reads()
    assert "sem-next-insights-card.js" in found["battery_spendable_kwh"]
    assert "target_peak_limit" in found, "a states[...] holder is seen"
    assert "heat_pump_cost_of_heat" in found, "a state object handed on is seen"


def test_every_card_read_entity_keeps_its_attributes_or_is_decided():
    bad = sorted(k for k in _card_attribute_reads()
                 if not _keeps_attributes(k) and k not in _DECIDED)
    assert not bad, (
        "a card reads these entities' attributes, and a None value makes "
        "the entity unavailable, which drops them (#1569). Add the key to "
        f"sensor._NONE_IS_UNKNOWN or decide it in _DECIDED: {bad}")
    stale = sorted(k for k in _DECIDED if k not in _card_attribute_reads())
    assert not stale, f"no card reads these any more: {stale}"
