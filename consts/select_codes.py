"""(#1610) The device code behind an option a select lists.

go-e's API names its force state ``frc`` and its phase mode ``psm`` by
number: ``frc`` 0 is neutral (the box decides), 1 is "don't charge", 2 is
"charge"; ``psm`` 0 is auto, 1 is one phase, 2 is three phases. Installs
detected before #1610 saved the number for a go-e; detection
(``hardware_detection._discover_goecharger_mqtt``) now saves the listed
option when the registry knows the options, else still the number. A user
reading go-e's own docs types the number too.

marq24's integration (``goecharger_api2``) lists those numbers as the
options, so the number is written as it is. syssi's MQTT integration
(``goecharger_mqtt``) lists words: since its June 2026 release the slugs
``neutral`` / ``dont_charge`` / ``charge``, before that the English labels
"Neutral" / "Don't charge" / "Charge"; ``psm`` likewise ``auto`` /
``one_phase`` / ``three_phases``, before "Auto" / "Force single phase" /
"Force three phases" (its ``definitions/select.py``, main and the commit
before c66f86b2, read 02.01.2027). It turns the option back into the number
on its own (``legacy_options``).
Home Assistant refused SEM's "2" there, so a go-e on MQTT never started.

Fronius's Wattpilot runs go-e's firmware; its integration (mk-maddin's
``wattpilot``, ``select.yaml``) lists "Neutral" / "Stopped" / "Forced on"
and "Auto" / "1 Phase" / "3 Phases". SEM does not fill those options in
(the user does), so a user who types go-e's number is understood too.

Keyed by the integration (the registry platform), then by the go-e key the
entity carries in its translation key or unique id
(syssi ``<serial>-select-frc-frc``, Wattpilot ``<charger>-frc``). Each
code lists every spelling that integration ever gave its option. :func:`utils.select_option.listed_option`
maps a code to the ONE listed option here, never by position.
"""
from __future__ import annotations

from typing import Dict, Final, Tuple

SELECT_CODES: Final[Dict[str, Dict[str, Dict[str, Tuple[str, ...]]]]] = {
    "goecharger_mqtt": {
        "frc": {
            "0": ("neutral", "Neutral"),
            "1": ("dont_charge", "Don't charge"),
            "2": ("charge", "Charge"),
        },
        "psm": {
            "0": ("auto", "Auto"),
            "1": ("one_phase", "Force single phase"),
            "2": ("three_phases", "Force three phases"),
        },
    },
    "wattpilot": {
        "frc": {"0": ("Neutral",), "1": ("Stopped",), "2": ("Forced on",)},
        "psm": {"0": ("Auto",), "1": ("1 Phase",), "2": ("3 Phases",)},
    },
}


#: (#1610) The code a charger's force-state select is handed back on when SEM
#: is removed or disabled: go-e's 0, neutral — the box's own logic decides,
#: as before SEM parked it. The start option (2, charge) would force a charge
#: on any car plugged in later, with nothing left to stop it. Written through
#: ``listed_option`` like every select write, so syssi gets ``neutral``,
#: Wattpilot "Neutral" and marq24 its listed "0".
HAND_BACK_CODES: Final[Dict[str, Dict[str, str]]] = {
    "goecharger_mqtt": {"frc": "0"},
    "goecharger_api2": {"frc": "0"},
    "wattpilot": {"frc": "0"},
}
