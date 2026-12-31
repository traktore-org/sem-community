"""(#1086) SEM's tools for AI assistants in Home Assistant.

Home Assistant's ``llm`` integration asks every integration's ``llm.py``
platform for tools. Tools given for the Assist API reach every
conversation agent that has Assist on (OpenAI, Anthropic, Google, Ollama
...) and the MCP Server. No sentence file is needed.

The read tools are always there. The change tools exist only while the
"Voice commands" switch is on (``write_intents_enabled``, the same gate the
handlers check themselves). Several SEM entries: like the intents, the
first loaded entry answers (``_coordinator_for``).

(#1535) Setup tools: the checklist, what SEM reads now, sensor candidates
and the Energy settings check read; two more change. All six answer only to
an admin: they name sensors and live watts that Assist's exposed-entity list
does not cover. The list offers them to a known user, and each call asks
Home Assistant whether that user is an admin (``_SetupTool``). The two that
change also need the switch (``_closed_gate``). Every tool answers small,
plain JSON and never raises; every name in it goes through ``plain_text``.
"""
from __future__ import annotations

import logging
from typing import Any

import voluptuous as vol

from homeassistant.components.llm import LLMTools
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import config_validation as cv, intent
from homeassistant.helpers.llm import (
    LLM_API_ASSIST, IntentResponseDict, IntentTool, LLMContext, Tool,
    ToolAnnotations, ToolInput, ToolResult,
)
from homeassistant.loader import async_get_integration

from .assist_intents import (
    EXPLAIN_HANDLERS, WRITE_HANDLERS, _coordinator_for, _entry_for,
    write_intents_enabled,
)
from .const import DOMAIN
from .setup_status import (
    build_setup_checklist, describe_checklist, issue_titles, plain_text,
    setup_facts,
)

# (#1389) HA wants every tool name to start with the integration domain.
TOOL_PREFIX = f"{DOMAIN}__"
TOOL_SETUP_STATUS = f"{TOOL_PREFIX}SemSetupStatus"
TOOL_DRAFT_ISSUE = f"{TOOL_PREFIX}SemDraftIssue"
# (#1535) setup: four that read, two that change
TOOL_SETUP_CHECKLIST = f"{TOOL_PREFIX}SemSetupChecklist"
TOOL_READINGS = f"{TOOL_PREFIX}SemReadings"
TOOL_SENSOR_CANDIDATES = f"{TOOL_PREFIX}SemSensorCandidates"
TOOL_ENERGY_SETUP_CHECK = f"{TOOL_PREFIX}SemEnergySetupCheck"
TOOL_ENERGY_SETUP_APPLY = f"{TOOL_PREFIX}SemEnergySetupApply"
TOOL_SET_SENSOR = f"{TOOL_PREFIX}SemSetSensor"

# How a tool behaves, for the assistant and for MCP clients. None reaches
# outside Home Assistant; none removes anything.
_READS = ToolAnnotations(
    read_only=True, destructive=False, idempotent=True, open_world=False)
_CHANGES = ToolAnnotations(
    read_only=False, destructive=False, idempotent=True, open_world=False)

# (#1535) what a closed gate says. The switch sits on SEM's device page; who
# can open that page can turn it on, so each setup call asks for an admin too.
GATE_SWITCH_OFF = ("To let me do this, turn on Voice commands on SEM's device "
                   "page (Settings › Devices & services › SEM).")
NEEDS_ADMIN = "Setting SEM up needs an admin of this Home Assistant."
_NOT_RUNNING = {"error": "SEM is not running."}
#: a sentence SEM wrote around a user's names: longer than a name, still short
_REASON_LIMIT = 300
_LOGGER = logging.getLogger(__name__)
_NOT_READY = {"error": "SEM status is not available yet."}
_logged_failure = False


def _note_failure(what: str) -> None:
    """Debug-log a tool failure once; a half-started SEM would repeat it."""
    global _logged_failure
    if not _logged_failure:
        _logged_failure = True
        _LOGGER.debug("(#1086) %s failed", what, exc_info=True)

PROMPT = (
    "SEM (Solar Energy Management) decides when battery, car charger and "
    "loads use power; Home Assistant measures. "
    "To set SEM up, call SemSetupChecklist and go item by item. "
    "Before any change, tell the user what will change and wait for a yes. "
    "SEM only adds to Home Assistant's Energy settings, it never changes or "
    "removes. In watch-only mode SEM changes no device. "
    "Setup tools need an admin; SemSetSensor works only in watch-only mode. "
    "Other Sem tools explain decisions and costs."
)

# (#1535) a title a person reads in a tool list
_INTENT_TITLES = {
    "SemWhyBattery": "Why the battery does this",
    "SemWhyCharger": "Why the charger does this",
    "SemWhyLoad": "Why a heat pump or load does this",
    "SemTonightCost": "Cost of tonight's charging",
    "SemGoodToChargeNow": "Is now a cheap time to charge",
    "SemSolarSavings": "What solar saved",
    "SemSetChargerTargetSoc": "Set the car's target level",
    "SemSkipChargerTonight": "Skip charging tonight",
    "SemForceChargeNow": "Charge the car now",
    "SemClearPlanOverride": "Back to the normal plan",
    "SemSetChargeMode": "Set the charge mode",
    "SemChargeNowUntil": "Charge now until a time",
    "SemSetPeakLimit": "Set the peak limit",
}


def _result(data: dict[str, Any]) -> ToolResult:
    """The answer as Home Assistant wants it; an ``error`` key marks one."""
    return ToolResult(data=data, error="error" in data)


def _user_id(llm_context: LLMContext) -> str | None:
    return getattr(getattr(llm_context, "context", None), "user_id", None) or None


async def _async_is_admin(hass: HomeAssistant, llm_context: LLMContext) -> bool:
    """Is the calling user an admin? No user, or one not found, is not."""
    user_id = _user_id(llm_context)
    if not user_id:
        return False
    try:
        user = await hass.auth.async_get_user(user_id)
    except Exception:  # noqa: BLE001 — could not ask is "no"
        return False
    return bool(user is not None and user.is_active and user.is_admin)


async def _closed_gate(hass: HomeAssistant, coordinator: Any,
                       llm_context: LLMContext) -> str | None:
    """Why a setup change is not allowed now, in one line; None when it is.

    (#1535) Two locks: an admin calling, and the "Voice commands" switch."""
    if not await _async_is_admin(hass, llm_context):
        return NEEDS_ADMIN
    if not write_intents_enabled(coordinator):
        return GATE_SWITCH_OFF
    return None


def _handlers_by_type(hass: HomeAssistant) -> dict[str, intent.IntentHandler]:
    return {h.intent_type: h for h in intent.async_get(hass)}


class SemIntentTool(IntentTool):
    """(#1430) An IntentTool that calls the intent by its OWN type.

    Since #1389 the tool's name carries the ``solar_energy_management__``
    prefix HA asks for. Home Assistant 2026.11 calls a tool's intent by its
    handler's type, but the 2026.8–2026.10 IntentTool calls it by the tool's
    NAME — the prefixed one — so every SEM command an AI sent there failed
    with "Unknown intent". One call path, the same on every version."""

    def __init__(self, name: str, handler: intent.IntentHandler,
                 annotations: ToolAnnotations = _CHANGES) -> None:
        super().__init__(
            name, handler, integration=DOMAIN, annotations=annotations,
            title=_INTENT_TITLES.get(handler.intent_type, handler.intent_type))
        self.intent_type = handler.intent_type

    async def async_call(
        self, hass: HomeAssistant, tool_input: ToolInput, llm_context: LLMContext,
    ) -> Any:
        slots = {key: {"value": val} for key, val in tool_input.tool_args.items()}
        response = await intent.async_handle(
            hass=hass,
            platform=llm_context.platform,
            intent_type=self.intent_type,
            slots=slots,
            text_input=None,
            context=llm_context.context,
            language=llm_context.language,
            assistant=llm_context.assistant,
            device_id=llm_context.device_id,
        )
        return ToolResult(data=IntentResponseDict(response))


def _tools_for(hass: HomeAssistant, classes: tuple[Any, ...],
               annotations: ToolAnnotations = _CHANGES) -> list[Tool]:
    """IntentTools for the handlers SEM registered; a missing one is skipped."""
    registered = _handlers_by_type(hass)
    return [SemIntentTool(TOOL_PREFIX + c.intent_type,
                          registered[c.intent_type], annotations)
            for c in classes if c.intent_type in registered]


async def build_setup_status(hass: HomeAssistant, coordinator: Any) -> dict[str, Any]:
    """Small summary of how SEM is set up. Reads only; derives nothing.

    (#1379) The facts come from ``setup_status.setup_facts``, the same
    reading the dashboard's first-run checklist is built from.
    """
    from .coordinator.coordinator import battery_unseen

    facts = setup_facts(hass, coordinator)
    chargers = facts["chargers"]
    watch_only = facts["watch_only"]
    integration = await async_get_integration(hass, DOMAIN)
    return {
        "version": str(integration.version),
        "watch_only": watch_only,
        "watch_only_note": (
            "SEM only watches and changes nothing." if watch_only
            else "SEM is controlling the hardware."),
        "chargers": {
            "count": len(chargers),
            "names": [plain_text(c.get("name") or c.get("id")) for c in chargers],
        },
        "battery_seen": not battery_unseen(coordinator),
        "forecast_source": facts["forecast_source"],
        "tariff_configured": facts["tariff_configured"],
        "open_repairs": await issue_titles(hass, facts["issues"]),
        # (#1362) set or not, where, and the selects to choose from
        "battery_grid_charge": facts["battery_grid_charge"],
    }


class SetupStatusTool(Tool):
    """Read-only: how SEM is set up."""

    name = TOOL_SETUP_STATUS
    title = "How SEM is set up"
    integration = DOMAIN
    annotations = _READS
    description = (
        "Summarise how SEM is set up: watch-only mode, chargers, battery, "
        "grid charge of the battery (set or not; if not, the selects on the "
        "battery's device and their options, to tell the user which to pick), "
        "forecast source, tariff, open repairs and version. Read-only."
    )

    async def async_call(
        self, hass: HomeAssistant, tool_input: ToolInput, llm_context: LLMContext
    ) -> Any:
        coordinator = _coordinator_for(hass)
        if coordinator is None:
            return _result(dict(_NOT_RUNNING))
        try:
            return _result(await build_setup_status(hass, coordinator))
        except Exception:  # noqa: BLE001 — a half-started SEM must not raise into the AI
            _note_failure("SemSetupStatus")
            return _result(dict(_NOT_READY))


class DraftIssueTool(Tool):
    """Read-only: prepares a bug report for a person to post."""

    name = TOOL_DRAFT_ISSUE
    title = "Prepare a bug report"
    integration = DOMAIN
    annotations = _READS
    description = (
        "Use when the user reports a problem with SEM and wants to tell its "
        "developers. Only prepares a draft; SEM posts nothing. Show the draft "
        "to the user and post it (repo, labels, title, body) only after the "
        "user agrees. If you cannot post, give the user the url."
    )
    parameters = vol.Schema({
        vol.Required("what_happened"): cv.string,
        vol.Optional("expected"): cv.string,
    })

    async def async_call(
        self, hass: HomeAssistant, tool_input: ToolInput, llm_context: LLMContext
    ) -> Any:
        coordinator = _coordinator_for(hass)
        if coordinator is None:
            return _result(dict(_NOT_RUNNING))
        try:
            from .issue_draft import build_draft
            args = tool_input.tool_args
            status = await build_setup_status(hass, coordinator)
            return _result(build_draft(
                hass, coordinator.config, status,
                str(args.get("what_happened") or ""), str(args.get("expected") or "")))
        except Exception:  # noqa: BLE001 — never raise into the AI
            _note_failure("SemDraftIssue")
            return _result({"error": "Could not prepare a draft."})


# ───────────────────────── (#1535) setup tools ─────────────────────────

class _SetupTool(Tool):
    """A setup tool: finds SEM, answers an admin, and never raises into the
    AI. No user (a voice satellite) and a user who is no admin get one line:
    these tools name sensors and live watts beyond Assist's exposed list."""

    integration = DOMAIN
    annotations = _READS

    async def async_call(
        self, hass: HomeAssistant, tool_input: ToolInput, llm_context: LLMContext
    ) -> ToolResult:
        coordinator = _coordinator_for(hass)
        if coordinator is None:
            return _result(dict(_NOT_RUNNING))
        try:
            if not await _async_is_admin(hass, llm_context):
                return _result({"error": NEEDS_ADMIN})
            args = tool_input.tool_args if isinstance(tool_input.tool_args, dict) else {}
            return _result(await self._answer(hass, coordinator, args, llm_context))
        except Exception:  # noqa: BLE001 — a half-started SEM must not raise into the AI
            _note_failure(self.name)
            return _result(dict(_NOT_READY))

    async def _answer(self, hass: HomeAssistant, coordinator: Any,
                      args: dict[str, Any], llm_context: LLMContext) -> dict[str, Any]:
        raise NotImplementedError


async def _changes_part(hass: HomeAssistant, coordinator: Any,
                        llm_context: LLMContext) -> dict[str, Any]:
    """What a read tool says about changes: allowed, or how to allow them."""
    closed = await _closed_gate(hass, coordinator, llm_context)
    return {"allowed": True} if closed is None else {"allowed": False, "how": closed}


class SetupChecklistTool(_SetupTool):
    """Read-only: the System screen's setup checklist, item by item."""

    name = TOOL_SETUP_CHECKLIST
    title = "SEM's setup checklist"
    description = (
        "Start here to set SEM up. Lists each setup item with done, what it "
        "is, and for an open item the next step: the page and field in Home "
        "Assistant, or the Sem tool that does it. Go item by item, then "
        "check SemReadings with the user. Read-only. Needs an admin."
    )

    async def _answer(self, hass: HomeAssistant, coordinator: Any, args: dict[str, Any], llm_context: LLMContext) -> dict[str, Any]:
        checklist = await build_setup_checklist(hass, coordinator)
        watch_only = bool(checklist["watch_only"])
        return {
            "done": checklist["done"], "total": checklist["total"],
            "items": describe_checklist(checklist),
            "things_to_check": [plain_text(t, 120) for t in
                                list(checklist["repairs"]["titles"])[:5]],
            "watch_only": watch_only,
            "watch_only_note": (
                "SEM only watches and changes no device. The user ends that "
                "on the SEM dashboard, Now screen: Let SEM take control."
                if watch_only else "SEM is controlling the hardware."),
            "changes": await _changes_part(hass, coordinator, llm_context),
        }


class ReadingsTool(_SetupTool):
    """Read-only: what SEM reads right now, in watts and in words."""

    name = TOOL_READINGS
    title = "What SEM reads now"
    description = (
        "What SEM reads right now for solar, grid, battery, house and each "
        "charger: watts, the direction in words, the sensor, its age in "
        "seconds, and whether SEM learned or was told the direction. Ask the "
        "user if it matches the home; it names where a wrong direction is "
        "fixed. Read-only. Needs an admin."
    )

    async def _answer(self, hass: HomeAssistant, coordinator: Any, args: dict[str, Any], llm_context: LLMContext) -> dict[str, Any]:
        from .setup_assist import build_readings
        out = build_readings(hass, coordinator)
        out["watch_only"] = bool(getattr(coordinator, "_observer_mode", False))
        return out


class SensorCandidatesTool(_SetupTool):
    """Read-only: the sensors SEM's detection proposes for one part."""

    name = TOOL_SENSOR_CANDIDATES
    title = "Sensors SEM proposes"
    description = (
        "For one missing part, the sensors SEM's own detection proposes: "
        "name, unit, device and why it fits, plus the sensor in use now. "
        "Parts: solar_power, grid_power, battery_power, battery_soc, "
        "grid_import_power, grid_export_power, charger_power, "
        "charger_energy. It proposes; it sets nothing. Needs an admin."
    )
    parameters = vol.Schema({
        vol.Required("part", description="One of the parts in the description."): cv.string,
    })

    async def _answer(self, hass: HomeAssistant, coordinator: Any, args: dict[str, Any], llm_context: LLMContext) -> dict[str, Any]:
        from .setup_assist import (
            PARTS, WATCH_ONLY_FIRST, sensor_candidates, unknown_part,
        )
        part = args.get("part")
        if not isinstance(part, str) or part not in PARTS:
            return unknown_part(part)
        out = sensor_candidates(hass, coordinator, part)
        if out.get("set_with"):
            closed = await _closed_gate(hass, coordinator, llm_context)
            if closed is None and getattr(coordinator, "_observer_mode", False) is not True:
                closed = WATCH_ONLY_FIRST.format(where=PARTS[part].where)
            if closed is not None:
                out["set_with"] = None
                out["changes"] = {"allowed": False, "how": closed}
        return out


class EnergySetupCheckTool(_SetupTool):
    """Read-only: what SEM knows that the Energy settings lack."""

    name = TOOL_ENERGY_SETUP_CHECK
    title = "What the Energy settings lack"
    description = (
        "Lists what the user set in SEM that Home Assistant's Energy "
        "settings do not hold yet: an id, a plain sentence, status (ready, "
        "needs_counter: a kWh counter is made first, or not_possible) and "
        "source (set by the user, or found by SEM: check that one). "
        "Read-only. Needs an admin."
    )

    async def _answer(self, hass: HomeAssistant, coordinator: Any, args: dict[str, Any], llm_context: LLMContext) -> dict[str, Any]:
        from .energy_setup import async_energy_setup_gaps
        entry = _entry_for(hass, coordinator)
        if entry is None:
            return dict(_NOT_READY)
        gaps = []
        for gap in await async_energy_setup_gaps(hass, entry):
            row: dict[str, Any]
            row = {"id": gap.id, "kind": gap.kind,
                   "what": plain_text(gap.reason, _REASON_LIMIT),
                   "status": gap.status, "source": gap.source}
            if gap.counters:
                row["counters_to_make"] = [plain_text(c.name) for c in gap.counters]
            gaps.append(row)
        out: dict[str, Any] = {"gaps": gaps[:20], "changes": await _changes_part(
            hass, coordinator, llm_context)}
        if not gaps:
            out["note"] = "Home Assistant's Energy settings hold everything set in SEM."
        elif out["changes"]["allowed"]:
            out["note"] = ("Show the user these items. After a yes, call "
                           "SemEnergySetupApply with the ids. It only adds.")
        return out


class _ChangeTool(_SetupTool):
    """A setup tool that writes: an admin and the switch, asked at the call."""

    annotations = _CHANGES

    async def _answer(self, hass: HomeAssistant, coordinator: Any, args: dict[str, Any], llm_context: LLMContext) -> dict[str, Any]:
        closed = await _closed_gate(hass, coordinator, llm_context)
        if closed is not None:
            return {"error": closed}
        return await self._change(hass, coordinator, args, llm_context)

    async def _change(self, hass: HomeAssistant, coordinator: Any,
                      args: dict[str, Any], llm_context: LLMContext) -> dict[str, Any]:
        raise NotImplementedError


async def _plain_error(hass: HomeAssistant, err: Exception) -> str:
    """A translated error as the English sentence SEM's texts hold for it."""
    key = getattr(err, "translation_key", None)
    if key and getattr(err, "translation_domain", None) == DOMAIN:
        try:
            from homeassistant.helpers.translation import async_get_translations
            from .setup_status import _fill
            texts = await async_get_translations(hass, "en", "exceptions", [DOMAIN])
            text = texts.get(f"component.{DOMAIN}.exceptions.{key}.message")
            if text:
                return plain_text(_fill(
                    text, getattr(err, "translation_placeholders", None)), _REASON_LIMIT)
        except Exception:  # noqa: BLE001 — the plain fallback below
            pass
    return "It did not work. Nothing more is known."


class EnergySetupApplyTool(_ChangeTool):
    """Adds the named items to Home Assistant's Energy settings."""

    name = TOOL_ENERGY_SETUP_APPLY
    title = "Add to the Energy settings"
    description = (
        "Adds items from SemEnergySetupCheck to Home Assistant's Energy "
        "settings. First show the user the items and get a yes. It only "
        "adds: nothing is changed or removed. Returns what was added and "
        "Home Assistant's own check of it."
    )
    parameters = vol.Schema({
        vol.Required("gaps", description="The ids to add, from SemEnergySetupCheck."):
            vol.All(cv.ensure_list, [cv.string]),
    })

    async def _change(self, hass: HomeAssistant, coordinator: Any, args: dict[str, Any], llm_context: LLMContext) -> dict[str, Any]:
        from homeassistant.exceptions import HomeAssistantError
        from .energy_setup import async_apply_energy_setup
        wanted = args.get("gaps")
        wanted = [wanted] if isinstance(wanted, str) else wanted
        wanted = [str(i) for i in wanted] if isinstance(wanted, list) else []
        entry = _entry_for(hass, coordinator)
        if entry is None:
            return dict(_NOT_READY)
        try:
            # works the items out again and refuses an id that is not open
            done = await async_apply_energy_setup(hass, entry, wanted)
        except HomeAssistantError as err:
            return {"error": await _plain_error(hass, err)}
        counters = [{"name": plain_text(h.get("name") or ""),
                     "entity_id": h.get("entity_id"), "counts": h.get("sensor")}
                    for h in done.get("helpers_created") or []]
        checked = done.get("validation")
        return {
            "added": list(done.get("applied") or []),
            "written": {gid: {k: plain_text(v) if isinstance(v, str) else v
                              for k, v in (row or {}).items()}
                        for gid, row in (done.get("written") or {}).items()},
            "counters_made": counters,
            "home_assistant_check": (
                "could not be run" if checked is None else {
                    gid: ([i.get("type") for i in issues] or "ok")
                    for gid, issues in checked.items()}),
            "note": "Added. Nothing that was there before was changed.",
        }


class SetSensorTool(_ChangeTool):
    """Sets one of SEM's own sensor picks, after the setup form's checks."""

    name = TOOL_SET_SENSOR
    title = "Set a sensor SEM reads"
    description = (
        "Sets the sensor SEM reads for a part: solar_power, grid_power, "
        "battery_power or battery_soc. Only in watch-only mode, and only a "
        "sensor SemSensorCandidates returns for that part. First tell the "
        "user the part and the sensor and get a yes. SEM saves it and "
        "reloads; if SEM does not start, the old sensor is put back."
    )
    parameters = vol.Schema({
        vol.Required("part", description=(
            "solar_power, grid_power, battery_power or battery_soc.")): cv.string,
        vol.Required("entity_id", description="The sensor's entity id."): cv.string,
    })

    async def _change(self, hass: HomeAssistant, coordinator: Any, args: dict[str, Any], llm_context: LLMContext) -> dict[str, Any]:
        from .setup_assist import async_set_sensor
        # it answers for itself: saved and running, or the old pick put back
        return await async_set_sensor(
            hass, _entry_for(hass, coordinator), coordinator,
            args.get("part"), args.get("entity_id"),
            context=getattr(llm_context, "context", None))


_SETUP_READ_TOOLS = (SetupChecklistTool, ReadingsTool, SensorCandidatesTool,
                     EnergySetupCheckTool)
_SETUP_CHANGE_TOOLS = (EnergySetupApplyTool, SetSensorTool)


@callback
def async_get_tools(
    hass: HomeAssistant, llm_context: LLMContext, api_id: str
) -> LLMTools | None:
    """SEM's tools for the Assist API; ``None`` for any other API or while
    SEM is not loaded."""
    if api_id != LLM_API_ASSIST:
        return None
    coordinator = _coordinator_for(hass)
    if coordinator is None:
        return None
    tools = _tools_for(hass, EXPLAIN_HANDLERS, _READS)
    tools += [SetupStatusTool(), DraftIssueTool()]
    # (#1535) the setup tools are an admin's. This list cannot ask who is an
    # admin (the lookup waits), so it offers them to a known user only, and
    # each call asks (``_SetupTool``). A voice satellite has no user.
    known_user = bool(_user_id(llm_context))
    if known_user:
        tools += [cls() for cls in _SETUP_READ_TOOLS]
    if write_intents_enabled(coordinator):
        tools += _tools_for(hass, WRITE_HANDLERS)
        if known_user:
            tools += [cls() for cls in _SETUP_CHANGE_TOOLS]
    return LLMTools(tools=tools, prompt=PROMPT)
