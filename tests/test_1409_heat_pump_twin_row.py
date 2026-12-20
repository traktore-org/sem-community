"""#1409 — the heat pump listed twice: "Heat pump" (SEM's) and "Warmtepomp"
(the reporter's Energy-settings individual device), both 1,160 W on the
NIBE "SMOS40" HA device.

#615 folds the Energy-settings row into SEM's heat pump only when the two
name the SAME entity. Here they don't: SEM's heat pump reads one NIBE power
sensor, the Energy-settings row a NIBE energy counter (and the power sensor
SEM derives for it from that device). Different entity ids, one appliance —
and the HA device that holds the heat pump's own climate entity says so.

The rule: an Energy-settings row whose power or energy sensor sits on the
HA device of a directly registered appliance's climate / water_heater entity
is that appliance. Never on a meter's device: a Shelly 3EM that measures the
heat pump on one channel and a dryer on another holds no climate entity, so
the dryer stays.

The fold runs in BOTH rosters built from the Energy-settings list: the card
payload (Health card, priority list) and the surplus controller (what the
day loop drives and the planner packs) — class 12's lesson from #748.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.solar_energy_management.coordinator.surplus_controller import (
    SurplusController,
)
from custom_components.solar_energy_management.features.device_registry import (
    UnifiedDevice,
    UnifiedDeviceRegistry,
)


def _box(hass, *, domain, name, entities):
    """One HA device in the real registries holding ``entities``."""
    from homeassistant.helpers import device_registry as dr
    from homeassistant.helpers import entity_registry as er
    from custom_components.solar_energy_management.tests.ha_plugin import MockConfigEntry

    entry = MockConfigEntry(domain=domain)
    entry.add_to_hass(hass)
    dev = dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={(domain, name)})
    reg = er.async_get(hass)
    for eid in entities:
        platform, obj = eid.split(".", 1)
        reg.async_get_or_create(platform, domain, obj, suggested_object_id=obj,
                                config_entry=entry, device_id=dev.id)
    return dev


class _FakeHP:
    """SEM's own heat pump / hot water as held in ``SurplusController._devices``."""

    def __init__(self, did, *, climate=None, entity=None, power=None, energy=None):
        self.device_id = did
        self.name = did
        self.priority = 4
        self.rated_power = 2000
        self.is_active = False
        self.climate_entity_id = climate
        self.entity_id = entity
        self.power_entity_id = power
        self.energy_entity_id = energy
        self.is_ev = False
        self.device_type = SimpleNamespace(value="setpoint")
        self.control_mode = SimpleNamespace(value="surplus")

    def get_current_consumption(self):
        return 0.0


class _FakeLoadManager:
    def __init__(self):
        self._devices = {}
        self._save_device_configuration = AsyncMock()


def _reg(hass, surplus, ed_devices):
    r = UnifiedDeviceRegistry(hass, surplus, _FakeLoadManager(), MagicMock())
    r._has_battery = False
    r._devices = list(ed_devices)
    return r


# The reporter's NIBE SMO S40: one HA device holds the climate system, the
# power sensor SEM's heat pump reads, and the counters the Energy settings use.
NIBE = (
    "climate.climate_system_s1",
    "sensor.current_power_used",          # SEM's heat pump "Power sensor"
    "sensor.instant_power",               # what SEM derives for the ED row
    "sensor.energy_used_total",           # the ED individual device
    "switch.use_room_sensor_s1",
)


def _warmtepomp(control=None) -> UnifiedDevice:
    return UnifiedDevice(
        energy_sensor="sensor.energy_used_total",
        power_sensor="sensor.instant_power",
        name="Warmtepomp",
        priority=5,
        control=control,
    )


def _nibe_hp() -> _FakeHP:
    return _FakeHP("heat_pump", climate="climate.climate_system_s1",
                   power="sensor.current_power_used")


@pytest.mark.asyncio
class TestCardPayload:
    async def test_reporters_twin_is_listed_once(self, hass):
        _box(hass, domain="nibe_heatpump", name="SMOS40", entities=NIBE)
        ed = _warmtepomp()
        sc = SurplusController(hass)
        sc._devices["heat_pump"] = _nibe_hp()
        rows = _reg(hass, sc, [ed]).get_devices_for_sensor()
        assert "heat_pump" in rows
        assert ed.device_id not in rows
        # what the Health card lists: one row per power entity holder
        with_power = [k for k, r in rows.items() if r.get("power_entity")]
        assert with_power == ["heat_pump"]

    async def test_the_old_exact_entity_rule_alone_keeps_it(self, hass):
        """Pins the cause: no entity is shared, so #615's rule keeps the twin."""
        _box(hass, domain="nibe_heatpump", name="SMOS40", entities=NIBE)
        ed = _warmtepomp()
        sc = SurplusController(hass)
        sc._devices["heat_pump"] = _nibe_hp()
        reg = _reg(hass, sc, [ed])
        shared = reg._direct_registration_entities() & {
            ed.power_sensor, ed.energy_sensor, ed.control_entity}
        assert shared == set()
        assert reg._is_direct_twin(ed, reg._direct_registration_entities(),
                                   set()) is False
        assert reg._is_direct_twin(ed, reg._direct_registration_entities(),
                                   reg._direct_appliance_devices()) is True

    async def test_hot_water_heater_device_folds_its_twin(self, hass):
        _box(hass, domain="econet", name="Boiler",
             entities=("water_heater.boiler", "sensor.boiler_energy",
                       "sensor.boiler_power"))
        ed = UnifiedDevice(energy_sensor="sensor.boiler_energy",
                           power_sensor="sensor.boiler_power",
                           name="Boiler", priority=6)
        sc = SurplusController(hass)
        sc._devices["hot_water"] = _FakeHP("hot_water", entity="water_heater.boiler")
        rows = _reg(hass, sc, [ed]).get_devices_for_sensor()
        assert "hot_water" in rows
        assert ed.device_id not in rows

    async def test_a_meter_channel_beside_the_heat_pump_stays(self, hass):
        """A 3EM measures the heat pump (phase A) and a dryer (phase B). The
        heat pump runs on relays, so no climate entity names the meter's
        device as the appliance: the dryer is its own load."""
        _box(hass, domain="shelly", name="Pro 3EM",
             entities=("sensor.pro3em_phase_a_power", "sensor.pro3em_phase_b_power",
                       "sensor.pro3em_phase_b_energy"))
        dryer = UnifiedDevice(energy_sensor="sensor.pro3em_phase_b_energy",
                              power_sensor="sensor.pro3em_phase_b_power",
                              name="Dryer", priority=6)
        sc = SurplusController(hass)
        sc._devices["heat_pump"] = _FakeHP(
            "heat_pump", entity="switch.sg1", power="sensor.pro3em_phase_a_power")
        rows = _reg(hass, sc, [dryer]).get_devices_for_sensor()
        assert dryer.device_id in rows

    async def test_heat_pump_on_another_device_keeps_the_meter_load(self, hass):
        _box(hass, domain="nibe_heatpump", name="SMOS40", entities=NIBE)
        _box(hass, domain="shelly", name="Pro 3EM",
             entities=("sensor.pro3em_phase_b_power", "sensor.pro3em_phase_b_energy"))
        dryer = UnifiedDevice(energy_sensor="sensor.pro3em_phase_b_energy",
                              power_sensor="sensor.pro3em_phase_b_power",
                              name="Dryer", priority=6)
        sc = SurplusController(hass)
        sc._devices["heat_pump"] = _nibe_hp()
        rows = _reg(hass, sc, [dryer]).get_devices_for_sensor()
        assert dryer.device_id in rows

    async def test_no_heat_pump_keeps_the_row(self, hass):
        _box(hass, domain="nibe_heatpump", name="SMOS40", entities=NIBE)
        ed = _warmtepomp()
        rows = _reg(hass, SurplusController(hass), [ed]).get_devices_for_sensor()
        assert ed.device_id in rows

    async def test_ed_row_on_the_climate_entity_itself_folds(self, hass):
        """A row whose control IS the heat pump's climate entity is the pump."""
        ed = UnifiedDevice(energy_sensor="sensor.other_energy", power_sensor=None,
                           name="Pump", priority=5,
                           control={"type": "climate",
                                    "entity": "climate.climate_system_s1"})
        sc = SurplusController(hass)
        sc._devices["heat_pump"] = _nibe_hp()
        rows = _reg(hass, sc, [ed]).get_devices_for_sensor()
        assert ed.device_id not in rows


@pytest.mark.asyncio
class TestSurplusRoster:
    async def test_twin_is_never_a_second_surplus_device(self, hass):
        """A twin with a control of its own would be driven beside SEM's heat
        pump and packed twice by the planner."""
        _box(hass, domain="nibe_heatpump", name="SMOS40", entities=NIBE)
        ed = _warmtepomp(control={"type": "switch",
                                  "entity": "switch.use_room_sensor_s1"})
        dishwasher = UnifiedDevice(
            energy_sensor="sensor.dishwasher_energy",
            power_sensor="sensor.dishwasher_power", name="Dishwasher",
            priority=6, control={"type": "switch", "entity": "switch.dishwasher"})
        sc = SurplusController(hass)
        sc._devices["heat_pump"] = _nibe_hp()
        _reg(hass, sc, [ed, dishwasher])._sync_to_surplus_controller()
        assert ed.device_id not in sc._devices
        assert "energy_dashboard_dishwasher" in sc._devices
        assert "heat_pump" in sc._devices

    async def test_twin_synced_before_the_heat_pump_is_dropped(self, hass):
        """Setup order: the registry syncs before SEM builds its heat pump. The
        twin registered then must go once the heat pump exists — not 35 s
        later at the re-discovery."""
        _box(hass, domain="nibe_heatpump", name="SMOS40", entities=NIBE)
        ed = _warmtepomp(control={"type": "switch",
                                  "entity": "switch.use_room_sensor_s1"})
        sc = SurplusController(hass)
        reg = _reg(hass, sc, [ed])
        reg._sync_to_surplus_controller()
        assert ed.device_id in sc._devices          # no heat pump yet
        sc._devices["heat_pump"] = _nibe_hp()        # __init__ builds it
        reg.drop_direct_twins_from_surplus()
        assert ed.device_id not in sc._devices
        assert "heat_pump" in sc._devices

    async def test_drop_keeps_a_service_registration(self, hass):
        _box(hass, domain="nibe_heatpump", name="SMOS40", entities=NIBE)
        ed = _warmtepomp(control={"type": "switch",
                                  "entity": "switch.use_room_sensor_s1"})
        sc = SurplusController(hass)
        reg = _reg(hass, sc, [ed])
        reg._sync_to_surplus_controller()
        reg._service_registrations[ed.device_id] = {"entity_id": "switch.x"}
        sc._devices["heat_pump"] = _nibe_hp()
        reg.drop_direct_twins_from_surplus()
        assert ed.device_id in sc._devices


@pytest.mark.unit
def test_setup_drops_twins_after_building_heat_pump_and_hot_water():
    """Source check: __init__ asks the registry to drop twins after the heat
    pump and hot water are built, not before."""
    from pathlib import Path
    src = (Path(__file__).resolve().parent.parent / "__init__.py").read_text()
    hw = src.index("coordinator._surplus_controller.register_device(hw_device)")
    hp = src.index("coordinator._surplus_controller.register_device(hp_extra)")
    drop = src.index(".drop_direct_twins_from_surplus()")
    assert drop > hw and drop > hp
