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


def test_what_the_inverter_reports_uses_the_inverter_device():
    """A fixed list: the inverter's power, temperature and state, and each
    PV string. SEM's own PV analyses and the car's solar state stay on SEM."""
    coordinator = Coordinator()

    for key in ("solar_power", "inverter_temperature", "solar_active",
                "pv_string_pv1_power", "pv_string_pv2_daily_energy"):
        assert device_info_for_key(coordinator, key)["identifiers"] == {
            ("solar_energy_management", "inverter")
        }, key
    for key in ("solar_charging_status", "pv_health", "pv_performance_vs_forecast",
                "pv_daily_specific_yield", "solar_forecast_today", "daily_solar_energy",
                "pv_string_pv1_power_extra", "inverter_temperature_max"):
        assert device_info_for_key(coordinator, key) is coordinator.device_info, key


def test_the_temperature_does_not_repeat_the_device_name():
    """The device is called Inverter, so the entity is Temperature."""
    for path in [ROOT / "strings.json", *sorted((ROOT / "translations").glob("*.json"))]:
        name = json.loads(path.read_text(encoding="utf-8"))[
            "entity"]["sensor"]["inverter_temperature"]["name"]
        device = {"strings": "Inverter"}.get(path.stem)
        assert " " not in name and "-" not in name, (path.name, name)
        if device:
            assert device not in name


def test_a_new_device_starts_in_the_sem_devices_area(hass):
    """An update moves entities off the SEM device; their room moves along."""
    from homeassistant.helpers import area_registry as ar
    from custom_components.solar_energy_management.tests.ha_plugin import MockConfigEntry

    entry = MockConfigEntry(domain="solar_energy_management")
    entry.add_to_hass(hass)
    coordinator = Coordinator()
    coordinator.hass = hass
    coordinator.config_entry = entry
    assert "suggested_area" not in device_info_for_key(coordinator, "solar_power")

    sem = dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={("solar_energy_management", "sem")}, name="SEM")
    assert "suggested_area" not in device_info_for_key(coordinator, "solar_power")

    area = ar.async_get(hass).async_create("Cellar")
    dr.async_get(hass).async_update_device(sem.id, area_id=area.id)
    for key in ("solar_power", "charger_zaptec_power", "battery_b2_power"):
        assert device_info_for_key(coordinator, key)["suggested_area"] == "Cellar", key
    assert device_info_for_key(coordinator, "charging_state") is coordinator.device_info

    # Home Assistant puts a device made with that suggestion into the area
    made = dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id,
        **device_info_for_key(coordinator, "solar_power"))
    assert made.area_id == area.id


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


# ── (#1547) The Battery device ─────────────────────────────────────────────

BATTERY = {("solar_energy_management", "battery")}

#: Battery entities that stay on the SEM device, each with its reason. A new
#: key that starts with ``battery_`` must be put here or on the Battery
#: device on purpose (``test_every_battery_key_is_placed_on_purpose``).
STAYS_ON_SEM = {
    "battery_priority_soc": "strategy",          # the zones SEM charges the car by
    "battery_buffer_soc": "strategy",
    "battery_auto_start_soc": "strategy",
    "battery_assist_max_power": "strategy",      # battery help for the car
    "battery_assist_min_surplus": "strategy",
    "battery_morning_drain_floor_soc": "strategy",
    "battery_may_export": "strategy",            # a permission SEM acts on
    "battery_house_sink_enabled": "strategy",
    "battery_peak_hold_enabled": "strategy",
    "battery_keep_full_to_cheap_end": "strategy",
    "battery_day_cheap_charge": "strategy",
    "battery_priority_status": "strategy",
    "battery_scheduler_state": "plan",
    "battery_scheduler_target_soc": "plan",
    "battery_scheduler_deficit_kwh": "plan",
    "battery_scheduler_reason": "plan",
    "battery_spendable_kwh": "forecast",
    "battery_dynamic_floor_pct": "forecast",
}
#: Examples without the prefix that stay as well: savings, flows, the car,
#: diagnostics, SEM's own history.
ALSO_ON_SEM = (
    "daily_battery_savings", "monthly_battery_savings", "yearly_battery_savings",
    "flow_solar_to_battery_power", "flow_grid_to_battery_power",
    "flow_battery_to_home_power", "flow_battery_to_grid_power",
    "flow_battery_to_grid_energy", "flow_battery_to_ev_power",
    "flow_battery_to_ev_energy", "lifetime_ev_battery_share", "vehicle_soc",
    "ev_power", "ev_remaining_range", "diag_battery_sign",
    "diag_battery_capacity", "backfill_battery_nights",
    "forecast_spending_enabled", "energy_plan",
)


def _battery_keys():
    from custom_components.solar_energy_management.utils import device_info
    return device_info._BATTERY_KEYS


def _all_keys() -> dict[str, str]:
    """Every entity key SEM can build → its platform: the description lists
    of each platform, and what three real installs built (the contract of
    #1523), which adds the entities made in the setup code."""
    from custom_components.solar_energy_management.binary_sensor import BINARY_SENSOR_TYPES
    from custom_components.solar_energy_management.button import BUTTONS
    from custom_components.solar_energy_management.number import NUMBER_TYPES
    from custom_components.solar_energy_management.select import SELECT_TYPES
    from custom_components.solar_energy_management.sensor import SENSOR_TYPES
    from custom_components.solar_energy_management.switch import SWITCH_TYPES

    keys = {
        d.key: domain
        for domain, descriptions in (
            ("sensor", SENSOR_TYPES), ("number", NUMBER_TYPES),
            ("switch", SWITCH_TYPES), ("binary_sensor", BINARY_SENSOR_TYPES),
            ("button", BUTTONS), ("select", SELECT_TYPES))
        for d in descriptions
    }
    saved = json.loads(
        (ROOT / "tests/fixtures/1523_entity_contract.json").read_text(encoding="utf-8"))
    for install in saved.values():
        for entity_id in install:
            domain, object_id = entity_id.split(".")
            keys.setdefault(object_id.removeprefix("sem_"), domain)
    return keys


def test_the_battery_device():
    info = device_info_for_key(Coordinator(), "battery_power")

    assert info["identifiers"] == BATTERY
    assert info["name"] == "Battery"
    assert info["model"] == "Battery"
    assert info["entry_type"] is dr.DeviceEntryType.SERVICE
    assert info["manufacturer"] == SEM_MAKER


def test_what_the_battery_reports_and_its_settings_use_the_battery_device():
    coordinator = Coordinator()
    keys = _battery_keys()
    assert len(keys) == 22
    for key in keys:
        assert device_info_for_key(coordinator, key)["identifiers"] == BATTERY, key


def test_every_listed_battery_key_is_a_real_entity():
    """A key nothing builds would sit on the list for nothing."""
    assert not _battery_keys() - set(_all_keys())


def test_strategy_flows_the_car_and_diagnostics_stay_on_sem():
    coordinator = Coordinator()
    real = _all_keys()
    for key in (*STAYS_ON_SEM, *ALSO_ON_SEM):
        assert key in real, key
        assert device_info_for_key(coordinator, key) is coordinator.device_info, key
    for key in real:
        if key.startswith(("flow_", "ev_", "diag_", "forecast_")):
            assert device_info_for_key(coordinator, key) is coordinator.device_info, key


def test_a_longer_key_is_not_a_battery_key():
    """The list is exact: nothing is matched by how a key starts."""
    coordinator = Coordinator()
    for key in ("battery_power_extra", "battery", "battery_socket", "ev_battery_power"):
        assert device_info_for_key(coordinator, key) is coordinator.device_info, key


def test_no_key_is_on_two_lists():
    from custom_components.solar_energy_management.utils.device_info import (
        is_battery_key, is_inverter_key,
    )
    keys = _battery_keys()
    assert not keys & set(STAYS_ON_SEM)
    assert not keys & set(ALSO_ON_SEM)
    for key in _all_keys():
        assert not (is_battery_key(key) and is_inverter_key(key)), key
    for key in keys:
        assert not is_inverter_key(key), key
        assert not key.startswith(("charger_", "battery_b")), key


def test_every_battery_key_is_placed_on_purpose():
    """A new ``battery_…`` entity goes on the Battery device or on the list
    of those that stay on SEM; it never lands somewhere by default."""
    import re
    per_pack = re.compile(r"^battery_b\d+_")
    unplaced = sorted(
        f"{domain}.{key}" for key, domain in _all_keys().items()
        if key.startswith("battery_") and not per_pack.match(key)
        and key not in _battery_keys() and key not in STAYS_ON_SEM)
    assert not unplaced, unplaced
    assert sum(k.startswith("battery_") for k in _all_keys()) > 30


def test_a_battery_or_inverter_word_anywhere_in_a_key_is_placed_on_purpose():
    """A key such as daily_battery_x or inverter_x does not start with
    battery_: it is on a device list, on a stay list, or belongs to a flow,
    the car, a pack or a diagnostic."""
    import re
    from custom_components.solar_energy_management.utils.device_info import (
        is_battery_key, is_inverter_key,
    )
    by_rule = re.compile(r"^(flow_|ev_|diag_|forecast_|charger_|battery_b[0-9]+_|pv_string_)")
    unplaced = sorted(
        f"{domain}.{key}" for key, domain in _all_keys().items()
        if ("battery" in key or "inverter" in key)
        and not by_rule.match(key)
        and not is_battery_key(key) and not is_inverter_key(key)
        and key not in STAYS_ON_SEM and key not in ALSO_ON_SEM)
    assert not unplaced, unplaced


def test_a_home_without_a_battery_gets_no_battery_device():
    """Every entity of the Battery device needs the battery, so none of them
    is built without one and the device is never made."""
    from custom_components.solar_energy_management.coordinator.install_modules import (
        Module, Presence, all_unknown, entity_kept,
    )
    presence = {**all_unknown(), Module.BATTERY: Presence.ABSENT}
    real = _all_keys()
    # made in the setup code, behind the same answer (``select._has_battery``)
    in_setup = {"battery_mode", "battery_reserve_soc"}
    for key in _battery_keys() - in_setup:
        assert not entity_kept(real[key], key, presence), key


def test_several_batteries_totals_on_battery_packs_on_battery_n():
    coordinator = Coordinator()
    for key in ("battery_power", "battery_soc", "battery_capacity",
                "daily_battery_charge_energy"):
        assert device_info_for_key(coordinator, key)["identifiers"] == BATTERY, key
    for key, number in (("battery_b1_power", 1), ("battery_b2_soc", 2),
                        ("battery_b2_status", 2), ("battery_b1_capacity_kwh", 1),
                        ("battery_b1_mode", 1), ("battery_b2_reserve_soc", 2)):
        info = device_info_for_key(coordinator, key)
        assert info["identifiers"] == {
            ("solar_energy_management", f"battery_b{number}")}, key
        assert info["name"] == f"Battery {number}"
    # the platform says which pack an entity belongs to; that wins
    info = device_info_for_key(coordinator, "battery_mode", battery_id="b2")
    assert info["identifiers"] == {("solar_energy_management", "battery_b2")}


def test_the_battery_device_name_follows_the_language():
    translations = json.loads(
        (ROOT / "dashboard/translations.json").read_text(encoding="utf-8"))
    for language, texts in translations.items():
        coordinator = Coordinator()
        coordinator.hass = SimpleNamespace(config=SimpleNamespace(language=language))
        assert device_info_for_key(coordinator, "battery_soc")["name"] == texts["battery"]


# ── The names on the Battery device ────────────────────────────────────────

#: How a language writes "battery" besides the dashboard's word: an
#: inflected form the stem does not cover, or a second word for it.
_OTHER_BATTERY_WORDS = {
    "fi": ("akun", "akulla", "akusta"),     # Akku → Akun: the stem changes
    "nl": ("accu",),
    "pl": ("akumulator",),
    "de": ("akku", "speicher"),
    "zh-Hans": ("电池",),
}


def _battery_words(language: str) -> tuple[str, ...]:
    """The stems a name on the Battery device may not carry: the dashboard's
    word without its ending (Batterie → batter, Bateria → bater, so
    "baterii" and "Batteriets" are caught too), and the other forms."""
    translations = json.loads(
        (ROOT / "dashboard/translations.json").read_text(encoding="utf-8"))
    texts = translations.get(language) or translations[language.split("-")[0]]
    word = texts["battery"].lower()
    stem = word.rstrip("aeiouyj") if word.isascii() else word
    assert len(stem) >= 3, (language, stem)
    return (stem, *_OTHER_BATTERY_WORDS.get(language, ()))


def _name_files():
    return [ROOT / "strings.json", *sorted((ROOT / "translations").glob("*.json"))]


def test_no_name_on_the_battery_device_says_battery_again():
    """The full name is "<device> <entity>": "Battery Power", never "Battery
    Battery Power". No compound is allowed either ("Batterieleistung",
    "Målt batterikapacitet"): any word of a name that starts with the
    language's battery word fails, and so does the Chinese word anywhere."""
    import re
    real = _all_keys()
    files = _name_files()
    assert len(files) == 17
    wrong = []
    for path in files:
        language = "en" if path.stem == "strings" else path.stem
        entity = json.loads(path.read_text(encoding="utf-8"))["entity"]
        stems = _battery_words(language)
        for key in sorted(_battery_keys()):
            name = entity[real[key]][key]["name"]
            assert name.strip(), (path.name, key)
            words = re.split(r"[^\w]+", name.lower())
            if any(w.startswith(stems) for w in words) or any(
                    not s.isascii() and s in name for s in stems):
                wrong.append((path.name, key, name))
    assert not wrong, wrong


def test_the_stems_catch_the_old_names():
    """The check above is not blind: it fails on the names it replaced."""
    import re
    old = {"en": "Battery Power", "de": "Batterieleistung", "fr": "Puissance batterie",
           "nl": "Gemeten accucapaciteit", "fi": "Akun latausteho", "pl": "Moc baterii",
           "sv": "Batteriets laddeffekt", "ro": "Temperatura bateriei",
           "hu": "Akkumulátor-ciklusok (becsült)", "cs": "Výkon baterie",
           "da": "Målt batterikapacitet", "zh-Hans": "今日蓄电池充电量",
           "es": "Potencia Batería", "it": "Stato Batteria", "pt": "SOC da bateria",
           "nb": "Batteri-SOC"}
    assert len(old) == 16
    for language, name in old.items():
        stems = _battery_words(language)
        words = re.split(r"[^\w]+", name.lower())
        assert any(w.startswith(stems) for w in words) or any(
            not s.isascii() and s in name for s in stems), (language, name, stems)


def test_names_on_the_battery_device_are_unique_per_platform():
    """Two sensors called "Power" on one device could not be told apart."""
    real = _all_keys()
    for path in _name_files():
        entity = json.loads(path.read_text(encoding="utf-8"))["entity"]
        seen: dict[tuple[str, str], str] = {}
        for key in sorted(_battery_keys()):
            name = entity[real[key]][key]["name"]
            other = seen.setdefault((real[key], name), key)
            assert other == key, (path.name, name, other, key)


def test_english_names_are_the_same_in_both_files():
    real = _all_keys()
    strings = json.loads((ROOT / "strings.json").read_text(encoding="utf-8"))["entity"]
    english = json.loads(
        (ROOT / "translations/en.json").read_text(encoding="utf-8"))["entity"]
    for key in _battery_keys():
        assert strings[real[key]][key] == english[real[key]][key], key


async def test_a_real_install_puts_the_battery_entities_on_the_battery_device(
        sem_real_hass, sem_config_entry):
    """Real Home Assistant: the device, the names a person reads, and the
    entity ids and unique ids, which are the ones the contract of #1523
    wrote down before the entities moved."""
    from homeassistant.helpers import entity_registry as er
    from .test_services_real import _seed_sem_input_sensors
    hass, entry = sem_real_hass, sem_config_entry
    _seed_sem_input_sensors(hass)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    devices = dr.async_get(hass)
    battery = devices.async_get_device(identifiers=BATTERY)
    assert battery is not None
    assert battery.name == "Battery" and battery.model == "Battery"
    assert battery.entry_type is dr.DeviceEntryType.SERVICE
    sem = devices.async_get_device(identifiers={("solar_energy_management", "sem")})

    registry = er.async_get(hass)
    ours = {e.entity_id: e for e in
            er.async_entries_for_config_entry(registry, entry.entry_id)}
    saved = json.loads((ROOT / "tests/fixtures/1523_entity_contract.json")
                       .read_text(encoding="utf-8"))["every_part"]
    real = _all_keys()
    on_battery = {e.entity_id for e in ours.values() if e.device_id == battery.id}
    want = {f"{real[key]}.sem_{key}" for key in _battery_keys()}
    assert on_battery == want & set(ours)
    assert len(on_battery) >= 20
    for entity_id in on_battery:
        assert ours[entity_id].unique_id.replace(entry.entry_id, "<entry>") == \
            saved[entity_id]["unique_id"], entity_id
    for key in STAYS_ON_SEM:
        entity_id = f"{real[key]}.sem_{key}"
        if entity_id in ours:
            assert ours[entity_id].device_id == sem.id, entity_id

    assert hass.states.get("sensor.sem_battery_power").attributes[
        "friendly_name"] == "Battery Power"
    assert hass.states.get("sensor.sem_battery_soc").attributes[
        "friendly_name"] == "Battery SOC"
    assert hass.states.get("binary_sensor.sem_battery_charging").attributes[
        "friendly_name"] == "Battery Charging"
    assert hass.states.get("number.sem_battery_capacity").attributes[
        "friendly_name"] == "Battery Capacity"

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
