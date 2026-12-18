"""(#1510) A battery discharge limit read "stops powering the car" in a home
with no car.

The Why? card said "Battery · auto → stops powering the car" while grid power
was cheap and the battery kept its power for later. The home had no charger.
The reason sentence was right; the verb was not.

Root shape (class 190, round 3): a text named for one cause, given to a
command that many causes send. ``limit_discharge`` is the EV clamp, but also
the cheap-hour hold, the dear-hour hold, the peak limit and the grid-load
hold. ``no_limit`` stands for any of them on a pack SEM cannot cap. So the
verb and the no-limit reason must say what the battery does, never why.
The why sits in the reason code's own sentence.
"""
from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from pathlib import Path

import pytest

from custom_components.solar_energy_management.coordinator import reason_codes as RC
from custom_components.solar_energy_management.coordinator.charger_types import (
    BatteryIntent,
)
from custom_components.solar_energy_management.coordinator.decide_battery import (
    decide_battery,
)
from custom_components.solar_energy_management.coordinator.decision_log import (
    NO_LIMIT_VERB,
    DecisionLog,
    record_battery,
)
from custom_components.solar_energy_management.coordinator.sink_verdicts import (
    sink_verdicts,
)

from .test_970_keep_for_the_peak import _view

ROOT = Path(__file__).resolve().parents[1]
TR = json.loads((ROOT / "dashboard" / "translations.json").read_text("utf-8"))

#: Each language's word for "car", with its usual endings and compounds
#: (electric car, vehicle). "EV" is checked in every language, below.
CAR = {
    "en": r"\bcars?\b|\bvehicles?\b", "de": r"\b\w*autos?\b|fahrzeug\w*",
    "cs": r"\b\w*aut(?:o|a|u|em|y)\b|vozidl\w*", "da": r"\b(?:el)?bil(?:en|ens|er|erne)?\b",
    "es": r"\bcoches?\b|veh[ií]culo\w*", "fi": r"\b\w*aut(?:o|on|oa|ot|oon|ojen|olle|olla|osta|ossa)\b",
    "fr": r"\bvoitures?\b|v[ée]hicule\w*", "hu": r"\b\w*autó\w*|jármű\w*",
    "it": r"\b\w*auto\b|veicol\w*", "nl": r"\b\w*auto(?:'s)?\b|voertuig\w*",
    "no": r"\b(?:el)?bil(?:en|ens|er|ene)?\b", "pl": r"samoch\w*|\baut(?:o|a|u|em)\b|pojazd\w*",
    "pt": r"\bcarros?\b|ve[ií]culo\w*", "ro": r"\bmașin\w*|vehicul\w*",
    "sv": r"\b(?:el)?bil(?:en|ens|ar|arna)?\b|fordon\w*", "zh": r"车",
}
#: "EV" (and Finnish "EV:lle") in any language; upper case only.
EV = r"\bEVs?\b|\bEV:"

#: The words a limit shows on every screen, whatever its cause.
SHARED = ("why_verb_limit_discharge", "next_act_limit_discharge",
          "why_verb_no_limit", "next_act_no_limit",
          f"why_reason_{RC.BATTERY_NO_LIMIT}")


def _names_car(lang: str, text: str) -> bool:
    return bool(re.search(CAR[lang], str(text), re.IGNORECASE)
                or re.search(EV, str(text)))


def test_every_language_has_its_car_word():
    """The word list is real: each language's car sentence matches it."""
    assert set(CAR) == set(TR), "a language was added: give it its car word"
    for lang, table in TR.items():
        assert _names_car(lang, table[f"why_reason_{RC.BATTERY_CAR_NOT_ALLOWED}"]), lang
        assert _names_car(lang, table["next_lane_car"]), lang


@pytest.mark.parametrize("lang", sorted(TR))
def test_the_limit_words_name_no_car(lang):
    for key in SHARED:
        text = TR[lang][key]
        assert text, f"{lang} {key} is empty"
        assert not _names_car(lang, text), f"{lang} {key}: {text!r}"


def test_no_verb_and_no_battery_reason_without_a_car_names_one():
    """Class guard: a verb (``why_verb_*``, ``next_act_*``) names no cause,
    and a battery reason whose code is not about a car names no car.

    ``why_verb_normal`` is the mode name "auto", which de, cs, fi, it, nl and
    pl spell like their word for car; it is checked to be exactly that."""
    bad = []
    for lang, table in TR.items():
        for key, text in table.items():
            if key == "why_verb_normal":
                assert text.strip().lower() in ("auto", TR["en"][key]) or not _names_car(lang, text), (
                    f"{lang} {key}: {text!r}")
                continue
            verb = key.startswith(("why_verb_", "next_act_"))
            battery = key.startswith("why_reason_battery_") and "car" not in key
            if (verb or battery) and _names_car(lang, text):
                bad.append(f"{lang} {key}: {text!r}")
    assert not bad, "\n".join(bad)


# ── the reported home: no car, cheap grid power, the pack keeps its power ──

def _house(level, **kw):
    return sink_verdicts(
        now=datetime(2026, 12, 18, 2, 0, tzinfo=timezone.utc),
        tariff_level=level, upcoming=None, export_rate=None,
        export_rate_known=False, export_guard_enabled=False,
        house_sink_enabled=True, morning_window_enabled=False,
        departure=None, morning_hours=2.0, forecast_refills_pack=False,
        pacing_horizon_end=None, keep_full=False, **kw)["house"]


def _rows(decision, **kw):
    log = DecisionLog(None)
    record_battery(log, decision, value_w=decision.discharge_limit_w, **kw)
    return log.records()


def test_no_car_cheap_hour_the_row_names_no_car():
    """The reported case, end to end: no charger, a cheap hour, "House as a
    battery sink" on. SEM limits the pack; every language's row and reason
    for it name no car."""
    d = decide_battery(_view(home_w=1000.0, solar_w=0.0, soc=60.0,
                             allowed_w=None, ev=False,
                             verdict=_house("cheap", rate_cheap=True,
                                            sun_fits=False)))
    assert d.intent is BatteryIntent.LIMIT_DISCHARGE
    assert d.reason_code == RC.BATTERY_HOUSE_HELD
    for observer in (False, True):
        (row,) = _rows(d, observer=observer)
        verb = str(row["new"]).split(" ")[0]
        assert verb == "limit_discharge"
        for lang, table in TR.items():
            for key in (f"why_verb_{verb}", f"next_act_{verb}",
                        f"why_reason_{row['reason_code']}"):
                assert not _names_car(lang, table[key]), f"{lang} {key}: {table[key]!r}"


def test_a_pack_sem_cannot_cap_names_no_car():
    """The same hold on a pack with no limit control: the ``no_limit`` row
    and its reason name no car either."""
    d = decide_battery(_view(home_w=1000.0, solar_w=0.0, soc=60.0,
                             allowed_w=None, ev=False,
                             verdict=_house("cheap", rate_cheap=True,
                                            sun_fits=False)))
    assert d.intent is BatteryIntent.LIMIT_DISCHARGE
    from custom_components.solar_energy_management.coordinator.actuate_battery import (
        _no_limit,
    )
    (row,) = _rows(_no_limit(d, "no discharge limit control"), verb=NO_LIMIT_VERB)
    assert row["new"] == NO_LIMIT_VERB
    assert row["reason_code"] == RC.BATTERY_NO_LIMIT
    for lang, table in TR.items():
        for key in (f"why_verb_{NO_LIMIT_VERB}", f"next_act_{NO_LIMIT_VERB}",
                    f"why_reason_{RC.BATTERY_NO_LIMIT}"):
            assert not _names_car(lang, table[key]), f"{lang} {key}: {table[key]!r}"


def test_the_no_limit_words_still_differ_from_a_real_limit():
    """(#1427) "cannot limit" is not "limited", in every language."""
    for lang, table in TR.items():
        assert table["why_verb_no_limit"] != table["why_verb_limit_discharge"], lang
        assert table["next_act_no_limit"] != table["next_act_limit_discharge"], lang


def test_the_card_loader_ships_the_new_english_words():
    """The generated loader carries the English table the card falls back to."""
    loader = (ROOT / "dashboard" / "card" / "sem-localize.js").read_text("utf-8")
    assert "powering the car" not in loader
    assert '"why_verb_limit_discharge":"discharge limited"' in loader


#: (#1510) the battery sentence a home with no charger gets (Now, Plan)
NO_CHARGER = ("next_batt_holds_house_plain", "next_batt_need_plain",
              "next_why_batt_floor_plain", "next_batt_zones_plain",
              # the Devices battery panel
              "bq_buffer_plain", "bq_assist_max_plain", "bq_solar_gate_plain",
              "bq_priority_sub_plain")


@pytest.mark.parametrize("lang", sorted(TR))
def test_the_no_charger_battery_words_name_no_car(lang):
    for key in NO_CHARGER:
        text = TR[lang].get(key)
        assert text, f"{lang} has no {key}"
        assert not _names_car(lang, text), f"{lang} {key}: {text!r}"
        if lang != "en":
            assert text != TR["en"][key], f"{lang} {key} is English"
    # the twin with a charger keeps its car
    for key in ("next_batt_holds_house", "next_batt_need_above", "next_why_batt_floor",
                "next_batt_zones_two", "bq_buffer", "bq_assist_max", "bq_solar_gate",
                "bq_priority_sub"):
        assert _names_car(lang, TR[lang][key]), f"{lang} {key}"


def test_the_bundle_picks_the_no_charger_words():
    bundle = (ROOT / "dashboard" / "card" / "dist" / "sem-cards.js").read_text("utf-8")
    for key in NO_CHARGER:
        assert key in bundle, key
