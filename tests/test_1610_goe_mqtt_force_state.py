"""#1610 — a go-e on MQTT never started: SEM wrote "2", the select lists words.

SEM stops and starts a go-e by its force state ``frc``: go-e's API numbers
it 0 neutral, 1 "don't charge", 2 "charge". Detection saved "2" and "1".
marq24's integration lists those numbers as the options. syssi's MQTT
integration (``goecharger_mqtt``) lists words — ``neutral``,
``dont_charge``, ``charge`` since June 2026, "Neutral", "Don't charge",
"Charge" before — so Home Assistant refused every start:

    Failed to start session on Go-e Charger: Option 2 is not valid for
    entity select.go_echarger_293734_frc, valid options are: neutral,
    dont_charge, charge

The car never charged, and the plan then read it as a car that takes no
power. The number is neither a label nor a spelling of the option, so the
#1039 mapping could not help. The fix maps a device code to the ONE option
the integration gives it (``consts/select_codes.py``), at every select
write and read, and detection saves the listed option.

The fake hass does what HA does: a select refuses an option it does not
list. Its registry knows the entity as syssi builds it.
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from custom_components.solar_energy_management.utils.select_option import (
    listed_option,
    option_codes,
    unlisted_options,
)

FRC = "select.go_echarger_293734_frc"
PSM = "select.go_echarger_293734_psm"
SLUGS = ["neutral", "dont_charge", "charge"]          # syssi since 06.2026
LABELS = ["Neutral", "Don't charge", "Charge"]        # syssi before
PSM_SLUGS = ["auto", "one_phase", "three_phases"]
MARQ = ["0", "1", "2"]                                # marq24 goecharger_api2


def _entry(entity_id, platform="goecharger_mqtt", translation_key=None,
           unique_id=None, options=None):
    key = entity_id.rsplit("_", 1)[-1]
    return SimpleNamespace(
        entity_id=entity_id, platform=platform, device_id="dev-goe",
        translation_key=key if translation_key is None else translation_key,
        unique_id=(f"293734-select-{key}-{key}" if unique_id is None
                   else unique_id),
        original_device_class=None, original_name=None, name=None,
        capabilities={"options": list(options)} if options else None,
        disabled_by=None, has_entity_name=True, entity_category=None,
        config_entry_id="entry-goe")


class _Refused(Exception):
    """HA's ServiceValidationError for an option the select does not list."""


class _Hass:
    """Selects that behave like HA's, and a registry that knows them."""

    def __init__(self, selects: dict, entries: dict | None = None):
        self.selects = {e: [s, list(o)] for e, (s, o) in selects.items()}
        self.entries = dict(entries or {})
        self.sent: list = []
        self.config = SimpleNamespace(language="de")
        self.states = SimpleNamespace(get=self._get)
        self.services = SimpleNamespace(
            async_call=self._call, has_service=lambda *a: False)

    def _get(self, eid):
        if eid in self.selects:
            state, options = self.selects[eid]
            return SimpleNamespace(state=state, attributes={"options": options})
        return None

    async def _call(self, domain, service, data=None, blocking=False, **kw):
        data = dict(data or {})
        self.sent.append((domain, service, data))
        if service == "select_option":
            state = self.selects[data["entity_id"]]
            if data["option"] not in state[1]:
                raise _Refused(f"Option {data['option']} is not valid for "
                               f"entity {data['entity_id']}")
            state[0] = data["option"]

    def options_sent(self, entity_id):
        return [d["option"] for _, s, d in self.sent
                if s == "select_option" and d.get("entity_id") == entity_id]

    def reads(self, entity_id):
        return self.selects[entity_id][0]


@pytest.fixture
def registry(monkeypatch):
    """``er.async_get(hass)`` answers from the fake hass's own entries."""
    from homeassistant.helpers import entity_registry as er

    def _async_get(hass):
        entries = getattr(hass, "entries", {})
        return SimpleNamespace(async_get=entries.get)
    monkeypatch.setattr(er, "async_get", _async_get)


def _syssi(state="neutral", options=SLUGS, **entry_kw):
    return _Hass({FRC: (state, options)}, {FRC: _entry(FRC, **entry_kw)})


# ── the table, as a pure function ─────────────────────────────────────

class TestOptionCodes:
    def test_syssi_slugs(self):
        assert option_codes("goecharger_mqtt", ["frc"], SLUGS) == {
            "neutral": ["0"], "dont_charge": ["1"], "charge": ["2"]}

    def test_syssi_labels_before_june_2026(self):
        assert option_codes("goecharger_mqtt", ["frc"], LABELS) == {
            "Neutral": ["0"], "Don't charge": ["1"], "Charge": ["2"]}

    def test_the_phase_mode(self):
        assert option_codes("goecharger_mqtt", ["psm"], PSM_SLUGS) == {
            "auto": ["0"], "one_phase": ["1"], "three_phases": ["2"]}

    def test_wattpilot(self):
        """Fronius's Wattpilot (go-e firmware), mk-maddin's select.yaml."""
        assert option_codes("wattpilot", ["abc123-frc", "abc123", "frc"],
                            ["Neutral", "Stopped", "Forced on"]) == {
            "Neutral": ["0"], "Stopped": ["1"], "Forced on": ["2"]}
        assert option_codes("wattpilot", ["psm"],
                            ["Auto", "1 Phase", "3 Phases"]) == {
            "Auto": ["0"], "1 Phase": ["1"], "3 Phases": ["2"]}

    @pytest.mark.parametrize("platform, keys", [
        ("goecharger_api2", ["frc"]),      # lists the numbers itself
        ("ohme", ["frc"]),                 # another integration
        ("goecharger_mqtt", ["lmo"]),      # a go-e key with no table
        ("goecharger_mqtt", []),           # nothing says which entity
        ("goecharger_mqtt", ["frc", "psm"]),   # two entries: no choice
        (None, ["frc"]),
    ])
    def test_nothing_outside_the_table(self, platform, keys):
        assert option_codes(platform, keys, SLUGS + PSM_SLUGS) == {}

    def test_an_option_the_select_does_not_list_gets_no_code(self):
        assert option_codes("goecharger_mqtt", ["frc"], ["charge", "x"]) == {
            "charge": ["2"]}


# ── the write path: the helper every select write goes through ────────

class TestListedOption:
    def test_the_reporters_start_and_stop(self, registry):
        hass = _syssi()
        assert listed_option(hass, FRC, "2") == "charge"
        assert listed_option(hass, FRC, "1") == "dont_charge"
        assert listed_option(hass, FRC, "0") == "neutral"

    def test_the_old_labels(self, registry):
        hass = _syssi(state="Neutral", options=LABELS)
        assert listed_option(hass, FRC, "2") == "Charge"
        assert listed_option(hass, FRC, "1") == "Don't charge"

    def test_the_key_from_the_unique_id_alone(self, registry):
        """An older syssi build with no translation key."""
        hass = _syssi(translation_key="")
        assert listed_option(hass, FRC, "2") == "charge"

    def test_never_by_position(self, registry):
        """Not by the index of the option: a key with no table keeps the
        number, and HA refuses it with its own error."""
        lmo = "select.go_echarger_293734_lmo"
        hass = _Hass({lmo: ("default", ["default", "awattar", "auto_stop"])},
                     {lmo: _entry(lmo)})
        assert listed_option(hass, lmo, "2") == "2"

    def test_marq24_lists_the_number(self, registry):
        eid = "select.goe_333972_frc"
        hass = _Hass({eid: ("0", MARQ)}, {eid: _entry(
            eid, platform="goecharger_api2", translation_key="frc",
            unique_id="goecharger_api2.goe_333972_frc")})
        assert listed_option(hass, eid, "2") == "2"

    def test_without_the_registry_entry_the_number_stays(self, registry):
        """Non-vacuous: the same select with no registry entry is what
        SEM wrote before the fix — the number."""
        hass = _Hass({FRC: ("neutral", SLUGS)})
        assert listed_option(hass, FRC, "2") == "2"
        assert unlisted_options(hass, FRC, "2") == SLUGS

    def test_a_listed_option_is_written_as_it_is(self, registry):
        assert listed_option(_syssi(), FRC, "charge") == "charge"


# ── the reporter's charger, end to end ────────────────────────────────

def _goe(hass, start="2", stop="1"):
    """The go-e as detection saved it before the fix: the numbers."""
    from custom_components.solar_energy_management.devices.base import (
        CurrentControlDevice,
    )
    dev = CurrentControlDevice(
        hass=hass, device_id="ev", name="Go-e Charger", priority=1,
        min_current=6, max_current=16, phases=3, voltage=230,
        power_entity_id="sensor.go_echarger_293734_nrg_12")
    dev.charge_mode_entity = FRC
    dev.charge_mode_start = start
    dev.charge_mode_stop = stop
    return dev


async def _noop(*_a, **_k):
    return None


@pytest.mark.asyncio
class TestTheReportersCharger:
    async def test_start_lands(self, registry):
        hass = _syssi(state="dont_charge")
        await _goe(hass).start_session()
        assert hass.options_sent(FRC) == ["charge"]
        assert hass.reads(FRC) == "charge"

    async def test_stop_lands(self, registry):
        hass = _syssi(state="charge")
        await _goe(hass).stop_session()
        assert hass.options_sent(FRC) == ["dont_charge"]
        assert hass.reads(FRC) == "dont_charge"

    async def test_the_bug_before_the_fix(self, registry):
        """Non-vacuous: no registry entry means no code table — HA refuses
        the "2", as on the reporter's box, and the select is unchanged."""
        hass = _Hass({FRC: ("dont_charge", SLUGS)})
        await _goe(hass).start_session()
        assert hass.options_sent(FRC) == ["2"]
        assert hass.reads(FRC) == "dont_charge"

    async def test_through_the_reconciler(self, registry):
        from custom_components.solar_energy_management.coordinator.charger_adapters import (
            adapter_for,
        )
        from custom_components.solar_energy_management.coordinator.charger_reconciler import (
            ChargerReconciler,
        )
        from custom_components.solar_energy_management.coordinator.charger_types import (
            ChargerDecision, ChargerIntent, ChargerPower,
        )
        hass = _syssi(state="dont_charge")
        dev = _goe(hass)
        adapter = adapter_for(dev)
        await ChargerReconciler(charger_id="ev", heartbeat_s=5.0).reconcile_and_apply(
            ChargerDecision(charger_id="ev", mode="min_plus_solar",
                            intent=ChargerIntent.CHARGE_AT_AMPS,
                            commanded_amps=10, reason="t", budget_w=0.0),
            adapter, ChargerPower(charger_id="ev", power_w=0.0), now=1.0)
        assert hass.reads(FRC) == "charge"

    async def test_observer_records_the_option_it_would_send(self, registry):
        hass = _syssi()
        dev = _goe(hass)
        dev.observer_mode = True
        await dev.start_session()
        assert hass.sent == []
        assert [c["data"]["option"] for c in dev.withheld_commands
                if c["service"] == "select.select_option"] == ["charge"]

    async def test_the_stop_read_back_knows_the_word(self, registry):
        """The #1474 check of the stop the box keeps: "dont_charge" is
        SEM's "1", "neutral" is not — so a box back on neutral after a
        restart is stopped again."""
        from custom_components.solar_energy_management.coordinator.charger_adapters import (
            adapter_for,
        )
        hass = _syssi(state="dont_charge")
        adapter = adapter_for(_goe(hass))
        assert adapter.stop_reads_held() is True
        hass.selects[FRC][0] = "neutral"
        assert adapter.stop_reads_held() is False


# ── detection saves the option the select lists ───────────────────────

class TestDetection:
    def _found(self, options):
        from custom_components.solar_energy_management.hardware_detection import (
            _discover_goecharger_mqtt,
        )
        return _discover_goecharger_mqtt([_entry(FRC, options=options)])

    def test_slugs(self):
        got = self._found(SLUGS)
        assert got["ev_charge_mode_entity"] == FRC
        assert (got["ev_charge_mode_start"], got["ev_charge_mode_stop"]) == (
            "charge", "dont_charge")

    def test_labels(self):
        got = self._found(LABELS)
        assert (got["ev_charge_mode_start"], got["ev_charge_mode_stop"]) == (
            "Charge", "Don't charge")

    def test_options_not_known_yet_keep_the_number(self):
        """Mapped when it is written (the class above)."""
        got = self._found(None)
        assert (got["ev_charge_mode_start"], got["ev_charge_mode_stop"]) == (
            "2", "1")


# ── the phase mode, the same table ────────────────────────────────────

class TestPhaseMode:
    def _hass(self, state="one_phase"):
        return _Hass({PSM: (state, PSM_SLUGS)}, {PSM: _entry(PSM)})

    def test_the_switch_writes_the_word(self, registry):
        from custom_components.solar_energy_management.coordinator.ev_phases import (
            phase_switch_command,
        )
        hass = self._hass()
        assert phase_switch_command(PSM, "2", hass) == (
            "select", "select_option",
            {"entity_id": PSM, "option": "three_phases"})
        assert phase_switch_command(PSM, "1", hass)[2]["option"] == "one_phase"

    @pytest.mark.parametrize("state, phases", [
        ("one_phase", 1), ("three_phases", 3), ("auto", None)])
    def test_the_setting_reads_the_word(self, registry, state, phases):
        from custom_components.solar_energy_management.coordinator.ev_control import (
            _switch_setting,
        )
        host = SimpleNamespace(hass=self._hass(state))
        assert _switch_setting(host, PSM, "1", "2") == phases


# ── a real Home Assistant registry ────────────────────────────────────

@pytest.mark.asyncio
class TestRealRegistry:
    """The registry probe against HA's own entity registry, as syssi's
    integration registers the select."""

    async def _frc(self, hass, options, translation_key="frc"):
        from homeassistant.helpers import entity_registry as er
        entry = er.async_get(hass).async_get_or_create(
            "select", "goecharger_mqtt", "293734-select-frc-frc",
            suggested_object_id="go_echarger_293734_frc",
            translation_key=translation_key)
        hass.states.async_set(entry.entity_id, options[0],
                              {"options": options})
        return entry.entity_id

    async def test_slugs(self, hass):
        eid = await self._frc(hass, SLUGS)
        assert listed_option(hass, eid, "2") == "charge"
        assert listed_option(hass, eid, "1") == "dont_charge"
        assert unlisted_options(hass, eid, "2") is None

    async def test_labels_without_a_translation_key(self, hass):
        eid = await self._frc(hass, LABELS, translation_key=None)
        assert listed_option(hass, eid, "2") == "Charge"

    async def test_another_platform_keeps_the_number(self, hass):
        from homeassistant.helpers import entity_registry as er
        entry = er.async_get(hass).async_get_or_create(
            "select", "some_other", "293734-select-frc-frc",
            suggested_object_id="other_frc", translation_key="frc")
        hass.states.async_set(entry.entity_id, "neutral", {"options": SLUGS})
        assert listed_option(hass, entry.entity_id, "2") == "2"


# ── guard: an option detection types must be one its select lists ─────

#: Every start/stop option detection may save as typed text, with where the
#: integration lists it. A new one fails here until someone checks that
#: integration's options — the #1610 number was never checked (class 116).
PINNED_OPTIONS = {
    "Instant Charging": "openwb2mqtt const.py: selector_chargepoint_chargemode options",
    "Stop": "openwb2mqtt const.py: selector_chargepoint_chargemode options",
    "max_charge": "ohme charge_mode options (consts/integration_roster.py)",
    "paused": "ohme charge_mode options (consts/integration_roster.py)",
}
_KEYS = ("ev_charge_mode_start", "ev_charge_mode_stop")


def _typed_options():
    """(file, line, text) for each string literal the package saves as a
    charger's start or stop option."""
    import ast
    import pathlib
    root = pathlib.Path(__file__).resolve().parent.parent
    out = []
    for path in sorted(root.rglob("*.py")):
        if "tests" in path.relative_to(root).parts:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            pairs = []
            if isinstance(node, ast.Assign):
                for t in node.targets:
                    if (isinstance(t, ast.Subscript)
                            and isinstance(t.slice, ast.Constant)
                            and t.slice.value in _KEYS):
                        pairs.append(node.value)
            elif isinstance(node, ast.Dict):
                pairs.extend(v for k, v in zip(node.keys, node.values, strict=True)
                             if isinstance(k, ast.Constant) and k.value in _KEYS)
            for v in pairs:
                if isinstance(v, ast.Constant) and isinstance(v.value, str):
                    out.append((path.name, v.lineno, v.value))
    return out


class TestTypedOptionsArePinned:
    def test_every_typed_option_is_pinned(self):
        typed = _typed_options()
        assert typed, "the scan found nothing: it no longer reads the package"
        loose = [t for t in typed if t[2] not in PINNED_OPTIONS]
        assert not loose, (
            f"{loose}: check the integration's select options, then pin it "
            "here with its source (#1610)")

    def test_the_go_e_numbers_are_not_typed_any_more(self):
        assert not [t for t in _typed_options() if t[2] in ("1", "2")]
