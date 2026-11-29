"""#1442 — the diagnostics file is attached to public issues. One scrubber
covers config, options and log lines: addresses, host names, emails, tokens,
serials and the user's own entity ids go; SEM's own ids and readings stay."""
from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from custom_components.solar_energy_management.diagnostics import (
    async_get_config_entry_diagnostics,
)
from custom_components.solar_energy_management.utils.redact import (
    scrub_payload,
    scrub_text,
)

from .test_diagnostics import coordinator, entry, mock_hass  # noqa: F401

# Built from parts so this file itself carries no real-looking address.
_PRIV_IP = ".".join(("10", "20", "30", "40"))
_LAN_IP = ".".join(("192", "168", "7", "9"))
_PUB_IP = ".".join(("203", "0", "113", "5"))


@pytest.mark.parametrize("text", [
    f"Modbus timeout on {_PRIV_IP}:502",
    f"connect to http://{_LAN_IP}:8123/api failed",
    f"host={_PUB_IP}",
    "Cannot reach homeassistant.local",
    "ping kitchen.lan failed",
    "https://myhome.duckdns.org/api/x",
    "https://abcd1234.ui.nabu.casa/",
    "mail me@example.com failed",
    "mac aa:bb:cc:dd:ee:ff seen",
    "serial: SN12345678 offline",
    "Authorization: Bearer abc.def.ghi",
    "password=hunter2 rejected",
    "api_key: sk_live_0123456789",
    "https://user:pw@broker.example.org/x",
    "latitude: 47.12345",
    "position 47.3769, 8.5417",
    "device 0123456789abcdef0123456789abcdef gone",
    "fe80:0000:0000:0000:0202:b3ff:fe1e:8329 up",
])
def test_private_things_are_scrubbed(text):
    out = scrub_text(text)
    for secret in (_PRIV_IP, _LAN_IP, _PUB_IP, ".local", ".lan", "duckdns",
                   "nabu.casa", "me@example.com", "aa:bb:cc:dd:ee:ff",
                   "SN12345678", "abc.def.ghi", "hunter2", "sk_live_0123456789",
                   "user:pw", "47.12345", "47.3769", "8.5417",
                   "0123456789abcdef0123456789abcdef", "fe80:"):
        assert secret not in out, (secret, out)


@pytest.mark.parametrize("text", [
    "sensor.sem_solar_power is 3200.5 W",
    "Plan 22:00 - 06:00 at 1300 W, need 15.0 kWh",
    "version 2026.11.19 ok",
    "ratio 0.4521, 0.5632",
    "loopback 127.0.0.1 listening",
    "see https://github.com/traktore-org/sem-community/issues/1",
    "at 12:34:56 charger stopped",
    "number.sem_charger_ev_charger_1_current set to 10",
])
def test_readable_facts_stay(text):
    assert scrub_text(text) == text


def test_own_entity_ids_become_a_stable_stand_in():
    own = {"number.my_wallbox_current", "switch.my_wallbox_enable"}
    a = scrub_text("Already running: number.my_wallbox_current and switch.my_wallbox_enable",
                   own_ids=own)
    assert "my_wallbox" not in a
    assert a.count("number.<redacted_") == 1 and a.count("switch.<redacted_") == 1
    # the same id gets the same stand-in in another line
    b = scrub_text("again number.my_wallbox_current", own_ids=own)
    assert a.split()[2].rstrip(",") in a and b.split()[1] == a.split()[2]


def test_script_logger_named_after_the_entity_is_scrubbed():
    own = {"number.my_wallbox_current_limit"}
    out = scrub_text("script.my_wallbox_current_limit_set_value Already running",
                     own_ids=own)
    assert "my_wallbox_current_limit" not in out


def test_payload_walk_keeps_numbers_and_structure():
    own = {"sensor.house_meter"}
    payload = {
        "a": [f"x {_PRIV_IP}", 3, 4.5, None, True],
        "b": {"c": "sensor.house_meter now 5", "d": ("t", f"{_LAN_IP}")},
        "sensor.house_meter": 1,
    }
    out = scrub_payload(payload, own_ids=own)
    assert out["a"][1:] == [3, 4.5, None, True]
    assert _PRIV_IP not in str(out) and _LAN_IP not in str(out)
    assert "house_meter" not in str(out)
    assert isinstance(out["b"]["d"], tuple)


def test_redacted_marker_is_left_alone():
    assert scrub_payload({"k": "**REDACTED**"}) == {"k": "**REDACTED**"}


@pytest.mark.asyncio
async def test_the_whole_download_is_scrubbed(mock_hass, entry, coordinator):  # noqa: F811
    from custom_components.solar_energy_management.utils.log_buffer import (
        SEMLogBuffer,
    )
    buf = SEMLogBuffer()
    buf._lines.append(f"2026-11-29 INFO (x) Modbus on {_PRIV_IP} timeout, mail a@b.example.org")
    buf._foreign.append("WARNING (homeassistant.components.number) number.my_wallbox_current refused")
    mock_hass.data = {
        "solar_energy_management": {entry.entry_id: coordinator},
        "solar_energy_management_log_buffer": buf,
    }
    entry.runtime_data = coordinator
    entry.data = {**dict(entry.data), "ev_charger_service_entity_id": "number.my_wallbox_current"}
    entry.options = {**dict(entry.options), "note_host": f"http://{_LAN_IP}:8123"}
    out = await async_get_config_entry_diagnostics(mock_hass, entry)
    text = str(out)
    for secret in (_PRIV_IP, _LAN_IP, "a@b.example.org", "my_wallbox_current"):
        assert secret not in text, secret
    assert any("timeout" in line for line in out["recent_logs"])
    assert any("refused" in line for line in out["foreign_logs"])
