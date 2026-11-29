"""#1444 — removing one of two SEM entries leaves the other's shared files.

Repairs, notifications and the card resource row belong to the install, not to
one entry: the second entry still needs the cards and its own Repairs. They go
with the LAST entry only, as the install-wide stores and labels already do.
"""
from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

from custom_components import solar_energy_management as sem
from custom_components.solar_energy_management import cleanup
from custom_components.solar_energy_management.const import DOMAIN


def _hass(entries):
    return SimpleNamespace(
        config_entries=SimpleNamespace(async_entries=lambda domain: entries))


def _run(entry, entries, monkeypatch):
    spies = {
        "delete_repairs": MagicMock(return_value=2),
        "async_deregister_resources": AsyncMock(return_value=["x"]),
        "dismiss_notifications": MagicMock(return_value=1),
    }
    for name, spy in spies.items():
        monkeypatch.setattr(cleanup, name, spy)
    monkeypatch.setattr(cleanup, "async_entry_stores_removed", AsyncMock(return_value=0))
    monkeypatch.setattr(cleanup, "async_delete_stores", AsyncMock(return_value=0))
    monkeypatch.setattr(cleanup, "delete_own_labels", MagicMock(return_value=0))
    asyncio.run(sem._async_take_sems_own_files(_hass(entries), entry))
    return spies


def _entry(entry_id):
    return SimpleNamespace(entry_id=entry_id, domain=DOMAIN)


def test_removing_one_of_two_entries_keeps_the_shared_files(monkeypatch):
    first, second = _entry("A" * 26), _entry("B" * 26)
    spies = _run(first, [first, second], monkeypatch)
    for name, spy in spies.items():
        assert not spy.called, (
            f"{name} ran while a second SEM entry still needs it (#1444)")


def test_removing_the_last_entry_takes_them(monkeypatch):
    only = _entry("A" * 26)
    spies = _run(only, [only], monkeypatch)
    for name, spy in spies.items():
        assert spy.called, f"{name} must run with the last entry"
