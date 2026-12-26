import json
from pathlib import Path
from types import SimpleNamespace

from custom_components.solar_energy_management.utils.device_info import device_info_for_key
from homeassistant.helpers import device_registry as dr
from custom_components.solar_energy_management.coordinator.coordinator import SEM_MAKER

ROOT = Path(__file__).resolve().parents[1]


class Coordinator:
    def __init__(self):
        self.hass = object()
        self.device_info = {
            "identifiers": {("solar_energy_management", "sem")},
            "name": "SEM",
        }
        self.config = {
            "ev_chargers": [{"id": "zaptec", "name": "Garage"}],
        }

    def _get_version(self):
        return "test"


def test_charger_entities_use_a_stable_charger_device():
    info = device_info_for_key(Coordinator(), "charger_zaptec_power")

    assert info["identifiers"] == {
        ("solar_energy_management", "charger_zaptec")
    }
    assert info["name"] == "Garage"
    assert info["entry_type"] is dr.DeviceEntryType.SERVICE
    assert info["manufacturer"] == SEM_MAKER


def test_unnamed_chargers_use_their_configured_position():
    coordinator = Coordinator()
    coordinator.config["ev_chargers"] = [{"id": "wallbox-a"}, {"id": "wallbox-b"}]

    info = device_info_for_key(coordinator, "charger_wallbox-b_power")

    assert info["name"] == "EV Charger 2"


def test_charger_key_does_not_match_another_configured_id_prefix():
    coordinator = Coordinator()
    coordinator.config["ev_chargers"] = [{"id": "zap"}]

    info = device_info_for_key(coordinator, "charger_zaptec_power")

    assert info is coordinator.device_info


def test_charger_id_1_does_not_match_the_id_0_prefix():
    coordinator = Coordinator()
    coordinator.config["ev_chargers"] = [
        {"id": "ev_charger"},
        {"id": "ev_charger_1"},
    ]

    info = device_info_for_key(coordinator, "charger_ev_charger_1_power")

    assert info["identifiers"] == {
        ("solar_energy_management", "charger_ev_charger_1")
    }
    assert info["name"] == "EV Charger 2"


def test_explicit_charger_id_wins_over_key_prefixes():
    coordinator = Coordinator()
    coordinator.config["ev_chargers"] = [
        {"id": "ev_charger"},
        {"id": "ev_charger_1"},
    ]

    info = device_info_for_key(
        coordinator, "charger_ev_charger_power", charger_id="ev_charger_1",
    )

    assert info["identifiers"] == {
        ("solar_energy_management", "charger_ev_charger_1")
    }


def test_grid_meter_rows_stay_on_the_sem_device():
    info = device_info_for_key(Coordinator(), "grid_power")

    assert info["identifiers"] == {
        ("solar_energy_management", "sem")
    }
    assert info["name"] == "SEM"


def test_battery_entities_use_a_stable_battery_device():
    info = device_info_for_key(Coordinator(), "battery_b2_soc")

    assert info["identifiers"] == {
        ("solar_energy_management", "battery_b2")
    }
    assert info["name"] == "Battery 2"
    assert info["entry_type"] is dr.DeviceEntryType.SERVICE
    assert info["manufacturer"] == SEM_MAKER


def test_inverter_entities_use_a_stable_inverter_device():
    info = device_info_for_key(Coordinator(), "solar_power")

    assert info["identifiers"] == {
        ("solar_energy_management", "inverter")
    }
    assert info["name"] == "Inverter"
    assert info["entry_type"] is dr.DeviceEntryType.SERVICE
    assert info["manufacturer"] == SEM_MAKER


def test_only_the_inverter_power_sensor_uses_the_inverter_device():
    coordinator = Coordinator()

    assert device_info_for_key(coordinator, "solar_power")["identifiers"] == {
        ("solar_energy_management", "inverter")
    }
    for key in ("inverter_temperature", "solar_charging_status"):
        assert device_info_for_key(coordinator, key) is coordinator.device_info, key


def test_other_entities_remain_on_the_sem_device():
    info = device_info_for_key(Coordinator(), "charging_state")

    assert info["identifiers"] == {
        ("solar_energy_management", "sem")
    }
    assert info["name"] == "SEM"


def test_battery_and_inverter_names_follow_the_home_assistant_language():
    translations = json.loads(
        (ROOT / "dashboard/translations.json").read_text(encoding="utf-8")
    )
    for language, texts in translations.items():
        coordinator = Coordinator()
        coordinator.hass = SimpleNamespace(
            config=SimpleNamespace(language=language)
        )

        battery = device_info_for_key(coordinator, "battery_b1_soc")
        inverter = device_info_for_key(coordinator, "solar_power")

        assert battery["name"] == f"{texts['battery']} 1", language
        assert inverter["name"] == texts["inverter"], language


def test_regional_chinese_falls_back_to_the_base_language():
    coordinator = Coordinator()
    coordinator.hass = SimpleNamespace(
        config=SimpleNamespace(language="zh-Hans")
    )

    assert device_info_for_key(coordinator, "battery_b1_soc")["name"] == "蓄电池 1"
    assert device_info_for_key(coordinator, "solar_power")["name"] == "逆变器"
