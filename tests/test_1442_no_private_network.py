"""#1442 — no tracked file carries the owner's home network.

The HACS zip, the docs and the tests are public. A private address or a
private ssh alias in any of them tells a stranger what the maintainer's
network looks like. Host names live in ``~/.config/sem/hosts.env``, never
in the repo; examples use placeholders (``<ha-host>``, ``192.0.2.10``).

A file that must name one lists itself in ``private_network_allowlist.txt``
(``path  # why``). Text in ``dist/`` is read like any other.

The patterns are built from parts so this file does not trip its own check.
"""
from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ALLOWLIST = Path(__file__).with_name("private_network_allowlist.txt")

_OCT = r"(?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)"
_ADDRESS = re.compile(
    r"(?<![\d.])(?:"
    + "|".join((
        "10" + r"\." + _OCT + r"\." + _OCT + r"\." + _OCT,
        "172" + r"\.(?:1[6-9]|2\d|3[01])\." + _OCT + r"\." + _OCT,
        "192" + r"\.168\." + _OCT + r"\." + _OCT,
    ))
    + r")(?![\d]|\.\d)")
_ALIAS = re.compile(r"\bha-(?:" + "|".join(("pr" + "od", "te" + "st", "ri" + "g")) + r")\b")
_PRIVATE_DOMAIN = re.compile(r"\.home\.arpa\b|traktore" + r"\.(?:org|ch|com)\b")

SKIP_NAMES = {"CLAUDE.md", ".mcp.json"}  # local, gitignored files
SKIP_DIRS = {".git", "node_modules", "__pycache__", ".venv", ".pytest_cache", ".claude", "graphify-out", "tmp"}


def _files() -> list[Path]:
    # The local test layout is a copy without .git: ask the source checkout
    # (SEM_SRC) which files are tracked, so local ignored files never count.
    src = os.environ.get("SEM_SRC")
    try:
        out = subprocess.run(
            ["git", "ls-files", "-z"], cwd=src if src and (Path(src) / ".git").exists() else ROOT,
            capture_output=True, check=True, text=True).stdout
        return [ROOT / p for p in out.split("\0") if p and (ROOT / p).exists()]
    except (OSError, subprocess.CalledProcessError):
        found = []
        for dirpath, dirnames, filenames in os.walk(ROOT):
            dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS
                            and not (d.startswith(".") and d != ".github")]  # local tool dirs
            found += [Path(dirpath) / f for f in filenames]
        return found


def _allowed() -> set[str]:
    if not ALLOWLIST.exists():
        return set()
    return {line.split("#", 1)[0].strip()
            for line in ALLOWLIST.read_text(encoding="utf-8").splitlines()
            if line.split("#", 1)[0].strip()}


def _scan(text: str) -> list[tuple[int, str]]:
    hits = []
    for n, line in enumerate(text.splitlines(), 1):
        if _ADDRESS.search(line) or _ALIAS.search(line) or _PRIVATE_DOMAIN.search(line):
            hits.append((n, line.strip()[:110]))
    return hits


def test_no_tracked_file_names_the_home_network():
    allowed = _allowed()
    hits = []
    for path in _files():
        rel = path.relative_to(ROOT)
        if (path.name in SKIP_NAMES or any(p in SKIP_DIRS for p in rel.parts)
                or str(rel) in allowed or not path.is_file()):
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue  # binary
        hits += [f"{rel}:{n}: {line}" for n, line in _scan(text)]
    assert not hits, ("a private address, ssh alias or host name ships "
                      "(use a placeholder, or a name from hosts.env):\n"
                      + "\n".join(hits))


def test_the_check_itself_catches_the_things_it_names():
    probes = [
        ".".join(("10", "1", "2", "3")),
        ".".join(("172", "16", "0", "9")),
        ".".join(("192", "168", "1", "1")),
        "ssh " + "ha-" + "prod",
        "box.home" + ".arpa",
    ]
    for probe in probes:
        assert _scan(f"see {probe} now"), probe
    for fine in ("192.0.2.10", "198.51.100.4", "version 2026.10.1.3", "172.32.0.1"):
        assert not _scan(f"see {fine} now"), fine


def test_allowlist_names_only_existing_files():
    missing = [p for p in _allowed() if not (ROOT / p).exists()]
    assert not missing, f"allowlist names files that are gone: {missing}"
