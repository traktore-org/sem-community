"""(#1563) Every price field says whether it is for buying or selling.

On the "How I pay" card @bjasiewicz could not tell which fields were for
buying and which for selling: "Dynamic price entity", "Feed-in entity",
"Grid fee", "Feed-in fee", "Export rate". The names said a source or a
mechanism, never the way the money goes.

The guard, in four parts:

1. Every row the "How I pay" group can show, and every field of the
   Configure → Tariff page, is sorted here into BUY, SELL or NEITHER (with
   a reason). A new field fails until someone decides.
2. In all 16 languages, a BUY name holds that language's word for buying
   and not its word for selling, and a SELL name the other way round.
3. The Configure dialog uses the same name as the card for each field.
4. The AI setup hint names the field by the name on the screen.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SRC = (ROOT / "dashboard" / "card" / "src" / "util" / "next-settings.js").read_text(encoding="utf-8")
CATALOGUE = json.loads((ROOT / "dashboard" / "translations.json").read_text(encoding="utf-8"))
DIALOG_FILES = [ROOT / "strings.json", *sorted((ROOT / "translations").glob("*.json"))]

#: Card label keys (dashboard/translations.json).
BUY_CARD = {
    "config_import_rate", "config_off_peak_rate", "next_more_off_peak",
    "next_more_vat", "next_more_markup", "next_more_energy_tax", "next_more_grid_fee",
    "next_more_price_basis", "config_dynamic_tariff_entity", "config_dynamic_forecast_entity",
}
SELL_CARD = {
    "next_row_export_rate", "next_more_fee_model", "next_more_fee_amount", "next_more_fee_tiers",
    "next_more_export_floor", "config_dynamic_feedin_entity",
}
NEITHER_CARD = {
    "config_tariff_mode": "the kind of tariff, not a price",
    "config_tariff_class_mode": "how SEM sorts hours into cheap and dear, not a price",
    "next_row_cheap_below": "a level that says its own meaning: cheap",
    "next_row_expensive_above": "a level that says its own meaning: expensive",
    "next_more_demand_charge": "per kW of the month's peak, not per kWh bought or sold",
    "next_more_preset": "fills the tax and fee fields, not a price",
    "config_tariff_schedule_entity": "the peak hours, not a price",
}
#: Card keys that are not rows of the group but name the same field elsewhere.
SELL_CARD_ELSEWHERE = {"config_export_value_threshold"}

#: Fields of the Configure → Tariff page (strings.json settings_tariff).
BUY_DIALOG = {
    "dynamic_tariff_entity", "dynamic_forecast_entity", "electricity_import_rate",
    "grid_import_surcharge", "electricity_off_peak_rate", "import_price_basis",
    "import_markup", "import_energy_tax", "import_vat_percent",
}
SELL_DIALOG = {
    "dynamic_feedin_entity", "electricity_export_rate", "feed_in_fee_model", "feed_in_fee",
    "feed_in_fee_tiers", "export_value_threshold",
}
NEITHER_DIALOG = {
    "tariff_mode": "the kind of tariff",
    "tariff_schedule_entity": "the peak hours",
    "demand_charge_rate": "per kW of the month's peak",
    "update_interval": "seconds between reads",
    "grid_import_power_entity": "a power sensor, not a price",
    "grid_export_power_entity": "a power sensor, not a price",
    "tariff_classification_mode": "how SEM sorts hours",
    "solar_forecast_source": "the solar forecast",
    "grid_co2_entity": "CO2 per kWh, not money",
    "outdoor_temperature_entity": "a thermometer",
    "tariff_value_preset": "fills the tax and fee fields",
}
#: Dialog field -> the card key that names it on "How I pay".
SAME_NAME = {
    "dynamic_tariff_entity": "config_dynamic_tariff_entity",
    "dynamic_forecast_entity": "config_dynamic_forecast_entity",
    "dynamic_feedin_entity": "config_dynamic_feedin_entity",
    "electricity_import_rate": "config_import_rate",
    "electricity_off_peak_rate": "config_off_peak_rate",
    "electricity_export_rate": "next_row_export_rate",
    "grid_import_surcharge": "next_more_grid_fee",
    "import_price_basis": "next_more_price_basis",
    "import_markup": "next_more_markup",
    "import_energy_tax": "next_more_energy_tax",
    "import_vat_percent": "next_more_vat",
    "feed_in_fee_model": "next_more_fee_model",
    "feed_in_fee": "next_more_fee_amount",
    "feed_in_fee_tiers": "next_more_fee_tiers",
    "export_value_threshold": "next_more_export_floor",
}

#: Per language: (buy word, sell word). A buy name matches the first and not
#: the second; a sell name the other way round. Lower case.
WORDS = {
    "en": (r"\bbuy|\bbought", r"\bsell|\bsold"),
    "de": (r"(?<!ver)kauf", r"verkauf"),
    "nl": (r"(?<!ver)ko(?:op|ch)", r"verko(?:op|ch|p)"),
    "fr": (r"achat|achet", r"vente|vend"),
    "es": (r"compr", r"vent|vend"),
    "it": (r"acquist", r"vend"),
    "pt": (r"compr", r"vend"),
    "pl": (r"zakup|kupi", r"sprzeda"),
    "cs": (r"nákup|nakoup", r"prodej|prodan|prodáv"),
    "da": (r"køb", r"salg|solgt|sælg"),
    "sv": (r"köp", r"sälj|såld"),
    "nb": (r"kjøp", r"salg|solgt|selg"),
    "fi": (r"osto|ostet", r"myy"),
    "hu": (r"vétel|vásárol", r"elad"),
    "ro": (r"cumpăr", r"vânz|vând|vinde"),
    "zh": (r"购|买", r"售|卖"),
}
_LANG_OF_FILE = {"strings": "en", "zh-Hans": "zh"}

#: The names the report quoted. None may come back in English.
OLD_NAMES = ("Dynamic price entity", "Feed-in entity", "Grid fee", "Feed-in fee", "Export rate")


def _block() -> str:
    start = SRC.index("// 1 · How I pay")
    return SRC[start:SRC.index("// 2 · What SEM may do", start)]


def _map(start: str, end: str, pattern: str) -> dict:
    part = SRC[SRC.index(start):SRC.index(end)]
    return dict(re.findall(pattern, part, re.M))


ROW_LABEL = _map("const ROW_LABEL = {", "const ACTION_LABEL", r"^\s*'?([a-z_.0-9]+)'?: '([a-z_0-9]+)',")
ENTITY_LABEL = _map("export const ENTITY_FIELDS = {", "export const CHARGER_ENTITY_FIELDS",
                    r"^\s*([a-z_0-9]+): \{[^}\n]*labelKey: '([a-z_0-9]+)'")


def _shown_keys() -> set:
    """Every label key a row of the "How I pay" group can carry."""
    block = _block()
    keys = set(re.findall(r"\[\s*'((?:next|config)_[a-z_0-9]+)'\s*,", block))
    opts = re.findall(r"(?:opt(?:Num|Select|Text|Entity|Switch)\(o|numSlot\(states|switchSlot\(states), '([a-z_.0-9]+)'", block)
    opts += re.findall(r"'([a-z_0-9]+_entity)'", block)
    opts += re.findall(r"ENTITY_FIELDS\.([a-z_0-9]+)\.labelKey", block)
    for opt in opts:
        if opt in ROW_LABEL:
            keys.add(ROW_LABEL[opt])
        elif opt in ENTITY_LABEL:
            keys.add(ENTITY_LABEL[opt])
    return keys


def _dialog(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))["options"]["step"]["settings_tariff"]["data"]


def _lang(path: Path) -> str:
    return _LANG_OF_FILE.get(path.stem, path.stem)


def _says(text: str, lang: str, way: str) -> bool:
    buy, sell = WORDS[lang]
    low = text.lower()
    has_buy, has_sell = bool(re.search(buy, low)), bool(re.search(sell, low))
    return (has_buy and not has_sell) if way == "buy" else (has_sell and not has_buy)


def _bare(label: str) -> str:
    """The dialog label without its trailing note in brackets."""
    return re.sub(r"\s*(\([^()]*\)|（[^（）]*）)\s*$", "", label).strip()


def _row(label: str) -> str:
    return label[:1].upper() + label[1:]


# ── 1. every field is sorted ──

def test_the_card_parse_sees_the_group():
    keys = _shown_keys()
    assert len(keys) >= 20, sorted(keys)
    assert {"config_dynamic_tariff_entity", "config_dynamic_feedin_entity",
            "next_more_grid_fee", "next_more_fee_model", "next_row_export_rate"} <= keys


def test_every_row_of_how_i_pay_is_sorted():
    sorted_keys = BUY_CARD | SELL_CARD | set(NEITHER_CARD)
    shown = _shown_keys()
    assert not shown - sorted_keys, f"decide buy, sell or neither: {sorted(shown - sorted_keys)}"
    assert not sorted_keys - shown, f"no longer a row: {sorted(sorted_keys - shown)}"


def test_every_field_of_the_tariff_page_is_sorted():
    fields = set(_dialog(ROOT / "strings.json"))
    sorted_fields = BUY_DIALOG | SELL_DIALOG | set(NEITHER_DIALOG)
    assert not fields - sorted_fields, f"decide buy, sell or neither: {sorted(fields - sorted_fields)}"
    assert not sorted_fields - fields, f"no longer a field: {sorted(sorted_fields - fields)}"


# ── 2. the name says it, in every language ──

def test_every_language_has_its_words():
    assert set(CATALOGUE) == set(WORDS)
    assert {_lang(p) for p in DIALOG_FILES} == set(WORDS)


@pytest.mark.parametrize("lang", sorted(WORDS))
def test_card_names_say_buy_or_sell(lang):
    t = CATALOGUE[lang]
    wrong = [(k, t[k]) for k in sorted(BUY_CARD) if not _says(t[k], lang, "buy")]
    wrong += [(k, t[k]) for k in sorted(SELL_CARD | SELL_CARD_ELSEWHERE) if not _says(t[k], lang, "sell")]
    assert not wrong, wrong


@pytest.mark.parametrize("path", DIALOG_FILES, ids=lambda p: p.name)
def test_dialog_names_say_buy_or_sell(path):
    lang, d = _lang(path), _dialog(path)
    wrong = [(k, d[k]) for k in sorted(BUY_DIALOG) if not _says(d[k], lang, "buy")]
    wrong += [(k, d[k]) for k in sorted(SELL_DIALOG) if not _says(d[k], lang, "sell")]
    assert not wrong, wrong


def test_the_words_tell_buy_from_sell():
    """The word lists themselves: a sell word is never read as a buy word."""
    assert _says("Kaufpreis", "de", "buy") and _says("Verkaufspreis", "de", "sell")
    assert not _says("Verkaufspreis", "de", "buy")
    assert _says("gekochte kWh", "nl", "buy") and _says("niet verkopen onder", "nl", "sell")
    assert not _says("Dynamic price entity", "en", "buy")
    assert not _says("Feed-in entity", "en", "sell")


def test_the_reported_names_are_gone():
    en_card = CATALOGUE["en"]
    shown = {en_card[k] for k in BUY_CARD | SELL_CARD | SELL_CARD_ELSEWHERE}
    for path in (ROOT / "strings.json", ROOT / "translations" / "en.json"):
        shown |= set(_dialog(path).values())
    bare = {_bare(s).lower() for s in shown}
    for old in OLD_NAMES:
        assert old.lower() not in bare, old


# ── 3. one name on both screens ──

_OPT_CALL = r"opt(?:Num|Select|Text|Entity|Switch)\(o, '([a-z_0-9]+)'"


def _field_labels() -> dict:
    """Field -> every label key the "How I pay" group can give its row:
    the sentence slot's (``ROW_LABEL`` / ``ENTITY_FIELDS``) and the
    All-settings entry that holds it, inline or through a ``const``."""
    block = _block()
    var_opt = {}
    for var, rest in re.findall(r"const (\w+) = (.+)", block):
        found = re.findall(_OPT_CALL, rest)
        if found:
            var_opt[var] = found[0]
    out: dict = {}
    for field, key in [*ROW_LABEL.items(), *ENTITY_LABEL.items()]:
        out.setdefault(field, set()).add(key)
    for key, expr in re.findall(r"\[\s*'((?:next|config)_[a-z_0-9]+)'\s*,\s*([^\]]+)\]", block):
        fields = re.findall(_OPT_CALL, expr)
        fields += [var_opt[v] for v in re.findall(r"\b(\w+)\b", expr) if v in var_opt]
        for field in fields:
            out.setdefault(field, set()).add(key)
    return out


def test_the_pairs_follow_the_card():
    """Each pair is the key the card really gives that field."""
    labels = _field_labels()
    for field, key in SAME_NAME.items():
        assert key in labels.get(field, set()), (field, key, labels.get(field))


@pytest.mark.parametrize("lang", sorted(WORDS))
def test_a_field_has_one_name_on_the_card(lang):
    """A field reached by two keys (sentence and All settings) reads the same."""
    t = CATALOGUE[lang]
    labels = _field_labels()
    for field in SAME_NAME:
        names = {_row(t[k]) for k in labels[field]}
        assert len(names) == 1, (field, names)


@pytest.mark.parametrize("path", DIALOG_FILES, ids=lambda p: p.name)
def test_the_dialog_uses_the_card_name(path):
    lang, d = _lang(path), _dialog(path)
    t = CATALOGUE[lang]
    wrong = [(f, d[f], t[k]) for f, k in SAME_NAME.items() if _bare(d[f]) != _row(t[k])]
    assert not wrong, wrong


def test_the_schedule_help_names_the_two_buy_prices():
    for lang, t in CATALOGUE.items():
        help_text = t["config_help_tariff_schedule_entity"].lower()
        off_peak = t["config_off_peak_rate"].lower()
        assert off_peak in help_text, lang
        # the peak price is named on its own, not only inside the off-peak name
        assert t["config_import_rate"].lower() in help_text.replace(off_peak, ""), lang


# ── 4. the AI setup hint ──

def test_the_setup_hint_names_the_fields_on_screen():
    from custom_components.solar_energy_management.setup_status import describe_checklist

    items = {i["key"]: i for i in describe_checklist({"items": [{"key": "price", "done": False}]})}
    step = items["price"]["next_step"]
    en = CATALOGUE["en"]
    assert en["config_dynamic_tariff_entity"] in step, step
    assert en["config_import_rate"] in step.replace(en["config_dynamic_tariff_entity"], ""), step
    assert "Import rate" not in step
