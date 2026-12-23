"""(#1442) One scrubber for everything a diagnostics download carries.

The file is attached to public issues. The old rule was a list of config keys
whose entity ids were hidden — and nothing for the log lines, where an error
text can hold an address, a host name, an email or a token, and where another
integration's warning names an entity id the config section had hidden.

This module works on patterns, not on key names, so a new setting or a new
log line is covered without a change here. It runs over the whole payload
(config, options, logs, every nested string) at the end of the dump.

What stays: SEM's own entity ids, numbers, times, versions, public URLs,
loopback. What goes: IPv4/IPv6 addresses, host names of the home network and
dynamic-DNS names, emails, MAC addresses, serials, tokens, passwords, URL
credentials, coordinates, 32-character registry ids and the user's own
entity ids (a stable ``domain.<redacted_N>`` stand-in, so a line still reads).
"""
from __future__ import annotations

import re
from collections.abc import Iterable
from typing import Any, cast

_HA_DOMAINS = frozenset({
    "sensor", "binary_sensor", "switch", "number", "select", "button",
    "climate", "water_heater", "light", "cover", "lock", "update", "event",
    "text", "time", "date", "datetime", "input_number", "input_boolean",
    "input_select", "input_text", "input_datetime", "input_button", "script",
    "automation", "scene", "group", "weather", "sun", "device_tracker",
    "person", "zone", "fan", "humidifier", "vacuum", "media_player",
    "notify", "camera", "alarm_control_panel", "siren", "valve", "calendar",
})

_PRIVATE_SUFFIX = r"(?:local|lan|localdomain|internal|intranet|corp|home\.arpa)"
_DYNAMIC_DNS = (r"(?:duckdns\.org|ui\.nabu\.casa|nabu\.casa|myfritz\.net|"
                r"dynv6\.net|no-ip\.\w+|dyndns\.\w+|ddns\.net|hopto\.org|"
                r"synology\.me|trycloudflare\.com)")

_CRED_URL = re.compile(r"(?i)(\b[a-z][a-z0-9+.\-]*://)[^/\s:@]+:[^/\s@]*@")
_BEARER = re.compile(r"(?i)\bbearer\s+[\w.\-~+/]+=*")
_JWT = re.compile(r"\beyJ[\w-]{8,}\.[\w-]{4,}\.[\w-]{4,}")
_GH_TOKEN = re.compile(r"\bgh[pousr]_\w{20,}")
_SECRET_KV = re.compile(
    r"(?i)\b(password|passwd|passphrase|secret|client[_-]?secret|token|"
    r"access[_-]?token|refresh[_-]?token|api[_-]?key|apikey|authorization|"
    r"webhook[_-]?id)\b([\"']?\s*[:=]\s*[\"']?)(?!<)[^\s\"',;&}\]]+")
_SERIAL_KV = re.compile(
    r"(?i)\b(serial(?:[ _]?(?:number|no))?|mac(?:[ _]?address)?)"
    r"([\"']?\s*[:=]\s*[\"']?)(?!<)[^\s\"',;&}\]]+")
_EMAIL = re.compile(
    r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9\-]+(?:\.[A-Za-z0-9\-]+)*\.[A-Za-z]{2,}")
_MAC = re.compile(r"\b(?:[0-9A-Fa-f]{2}[:\-]){5}[0-9A-Fa-f]{2}\b")
_IPV4 = re.compile(
    r"(?<![\d.])(?:(?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)\.){3}"
    r"(?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)(?!\d|\.\d)")
_IPV6_FULL = re.compile(
    r"(?<![\w:])(?:[0-9A-Fa-f]{1,4}:){7}[0-9A-Fa-f]{1,4}(?![\w:])")
_IPV6_SHORT = re.compile(
    r"(?<![\w:])(?:[0-9A-Fa-f]{1,4}:){1,7}:"
    r"(?:[0-9A-Fa-f]{1,4}(?::[0-9A-Fa-f]{1,4}){0,6})?(?![\w:])")
_DDNS = re.compile(
    r"(?i)\b[a-z0-9\-]+(?:\.[a-z0-9\-]+)*\." + _DYNAMIC_DNS + r"\b")
_PRIVATE_HOST = re.compile(
    r"(?i)(?<![\w.\-])[a-z0-9\-]+(?:\.[a-z0-9\-]+)*\." + _PRIVATE_SUFFIX
    + r"(?![\w\-])")
_URL_HOST = re.compile(r"(?i)(\b[a-z][a-z0-9+.\-]*://)([^/\s:@?#\"']+)")
_COORD_KV = re.compile(
    r"(?i)\b(lat(?:itude)?|lon(?:g|gitude)?|lng)\b([\"']?\s*[:=]\s*[\"']?)"
    r"-?\d{1,3}\.\d+")
_COORD_PAIR = re.compile(
    r"(?<![\d.\w])-?(?:[1-8]\d|[1-9]|90)\.\d{4,}\s*,\s*"
    r"-?(?:1[0-7]\d|[1-9]?\d)\.\d{4,}(?![\d\w])")
_REGISTRY_ID = re.compile(r"\b[0-9a-f]{32}\b")

_KEEP_IPV4_PREFIX = ("127.", "0.0.0.0")


def _ipv4(match: re.Match[str]) -> str:
    text = match.group(0)
    return text if text.startswith(_KEEP_IPV4_PREFIX) else "<ip>"


def _private_host(match: re.Match[str]) -> str:
    text = match.group(0)
    # ``sensor.local`` is an entity id, not a machine name
    if text.split(".", 1)[0].lower() in _HA_DOMAINS:
        return cast(str, text)
    return "<host>"


def _url_host(match: re.Match[str]) -> str:
    scheme, host = match.group(1), match.group(2)
    if host.startswith("<") or "." in host or host.lower() == "localhost":
        return cast(str, match.group(0))
    return f"{scheme}<host>"


def _own_id_pass(text: str, own_ids: dict[str, str]) -> str:
    for entity_id, stand_in in own_ids.items():
        if entity_id in text:
            text = re.sub(
                r"(?<![\w.])" + re.escape(entity_id) + r"(?!\w)", stand_in,
                text)
    return text


def _object_id_pass(text: str, own_objects: dict[str, str]) -> str:
    # Home Assistant logs a template number's script under a logger named
    # after the entity: ``script.<object_id>_set_value``.
    for obj, stand_in in own_objects.items():
        if obj in text:
            for prefix in ("script.", "automation.", "scene."):
                text = re.sub(
                    r"(?<=" + re.escape(prefix) + r")" + re.escape(obj)
                    + r"(?![A-Za-z0-9])", stand_in, text)
    return text


def own_id_maps(own_ids: Iterable[str] | None) -> tuple[dict[str, str], dict[str, str]]:
    """Stable stand-ins for the user's own ids: ``number.my_box`` ->
    ``number.<redacted_3>``; the same id gets the same stand-in everywhere."""
    full: dict[str, str] = {}
    objects: dict[str, str] = {}
    ids = sorted({str(i) for i in (own_ids or ()) if isinstance(i, str)
                  and len(i) >= 4 and i != "**REDACTED**"})
    for index, entity_id in enumerate(ids, start=1):
        domain, dot, obj = entity_id.partition(".")
        if dot and domain in _HA_DOMAINS or (dot and obj):
            full[entity_id] = f"{domain}.<redacted_{index}>"
            if len(obj) >= 8 and "_" in obj:
                objects[obj] = f"<redacted_{index}>"
        else:
            full[entity_id] = f"<redacted_{index}>"
    # longest first so ``number.a_b`` is not hit inside ``number.a_b_c``
    order = sorted(full, key=len, reverse=True)
    return ({k: full[k] for k in order},
            dict(sorted(objects.items(), key=lambda kv: -len(kv[0]))))


def scrub_text(text: str, own_ids: Iterable[str] | None = None, *,
               _maps: tuple[dict[str, str], dict[str, str]] | None = None) -> str:
    """Return ``text`` with private things replaced."""
    if not isinstance(text, str) or not text:
        return text
    full, objects = _maps if _maps is not None else own_id_maps(own_ids)
    if full:
        text = _own_id_pass(text, full)
    if objects:
        text = _object_id_pass(text, objects)
    text = _CRED_URL.sub(r"\1<credentials>@", text)
    text = _BEARER.sub("Bearer <secret>", text)
    text = _JWT.sub("<token>", text)
    text = _GH_TOKEN.sub("<token>", text)
    text = _SECRET_KV.sub(r"\1\2<secret>", text)
    text = _SERIAL_KV.sub(r"\1\2<serial>", text)
    text = _EMAIL.sub("<email>", text)
    text = _MAC.sub("<mac>", text)
    text = _IPV6_FULL.sub("<ip>", text)
    text = _IPV6_SHORT.sub("<ip>", text)
    text = _IPV4.sub(_ipv4, text)
    text = _DDNS.sub("<host>", text)
    text = _PRIVATE_HOST.sub(_private_host, text)
    text = _URL_HOST.sub(_url_host, text)
    text = _COORD_KV.sub(r"\1\2<coord>", text)
    text = _COORD_PAIR.sub("<coords>", text)
    text = _REGISTRY_ID.sub("<id>", text)
    return text


def scrub_payload(obj: Any, own_ids: Iterable[str] | None = None) -> Any:
    """Scrub every string in a nested payload (values and keys); numbers,
    booleans, None and container types stay as they are."""
    maps = own_id_maps(own_ids)

    def walk(value: Any, depth: int) -> Any:
        if depth > 40:
            return value
        if isinstance(value, str):
            return scrub_text(value, _maps=maps)
        if isinstance(value, dict):
            return {(scrub_text(k, _maps=maps) if isinstance(k, str) else k):
                    walk(v, depth + 1) for k, v in value.items()}
        if isinstance(value, list):
            return [walk(v, depth + 1) for v in value]
        if isinstance(value, tuple):
            return tuple(walk(v, depth + 1) for v in value)
        if isinstance(value, (set, frozenset)):
            return type(value)(walk(v, depth + 1) for v in value)
        return value

    return walk(obj, 0)


def collect_values(obj: Any, keys: Iterable[str]) -> set[str]:
    """Every string stored under one of ``keys`` at any depth — the values the
    config redaction hides, so the log scrub can hide the same ones."""
    wanted = set(keys)
    found: set[str] = set()

    def take(value: Any) -> None:
        if isinstance(value, str):
            found.add(value)
        elif isinstance(value, dict):
            for k, v in value.items():
                take(k)
                take(v)
        elif isinstance(value, (list, tuple, set, frozenset)):
            for v in value:
                take(v)

    def walk(value: Any, depth: int) -> None:
        if depth > 40:
            return
        if isinstance(value, dict):
            for k, v in value.items():
                if k in wanted:
                    take(v)
                else:
                    walk(v, depth + 1)
        elif isinstance(value, (list, tuple)):
            for v in value:
                walk(v, depth + 1)

    walk(obj, 0)
    return found
