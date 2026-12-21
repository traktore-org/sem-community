#!/usr/bin/env python3
"""Fail when an installed package differs from Home Assistant's own pin.

Usage:
    python scripts/check_ha_pins.py <path to homeassistant/package_constraints.txt>

Home Assistant runs with the exact versions in its package_constraints.txt.
pip does not read that file, so a CI install takes the newest release of
every package HA pins but nothing else does. On 21.12.2026 that was
habluetooth 10.0.1 where HA 2026.10.4 pins 7.1.2: the test plugin's
Bluetooth mock could not patch it, and every test errored at setup.

The workflows install again under HA's pins (``pip install -c``), then run
this: a pin that still differs stops CI at the install, by name, instead of
as thousands of setup errors.
"""

from __future__ import annotations

import re
import sys
from importlib import metadata
from pathlib import Path

_PIN = re.compile(r"^([A-Za-z0-9][A-Za-z0-9._-]*)==([^\s;#]+)\s*(?:#.*)?$")


def _canonical(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _same_version(installed: str, pinned: str) -> bool:
    try:
        from packaging.version import Version
    except ImportError:  # pragma: no cover - packaging ships with pip's venvs
        return installed == pinned
    try:
        return Version(installed) == Version(pinned)
    except ValueError:
        return installed == pinned


def pins(text: str) -> dict[str, str]:
    """``name==version`` lines without a marker: canonical name -> version."""
    out: dict[str, str] = {}
    for raw in text.splitlines():
        m = _PIN.match(raw.strip())
        if m:
            out[_canonical(m.group(1))] = m.group(2)
    return out


def installed() -> dict[str, str]:
    out: dict[str, str] = {}
    for dist in metadata.distributions():
        name = dist.metadata["Name"]
        if name:
            out[_canonical(name)] = dist.version
    return out


def differences(pinned: dict[str, str], have: dict[str, str]) -> list[str]:
    """Installed packages whose version is not HA's pin (missing ones are fine)."""
    return sorted(
        f"{name}: installed {have[name]}, Home Assistant pins {version}"
        for name, version in pinned.items()
        if name in have and not _same_version(have[name], version)
    )


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print(__doc__, file=sys.stderr)
        return 2
    path = Path(argv[1])
    pinned = pins(path.read_text(encoding="utf-8"))
    if not pinned:
        print(f"no pins read from {path}", file=sys.stderr)
        return 1
    wrong = differences(pinned, installed())
    if wrong:
        print("Installed packages differ from Home Assistant's own pins:", file=sys.stderr)
        for line in wrong:
            print(f"  {line}", file=sys.stderr)
        return 1
    print(f"all installed packages match Home Assistant's {len(pinned)} pins")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
