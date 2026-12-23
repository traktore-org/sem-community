# Test coverage (internal note)

Internal note, not user documentation. Measured on 23.12.2026 on branch `feature/1523-rest`, Home Assistant 2026.12.2.

**91.95 %** of the integration's lines run in the test suite: 64248 of 69873 statements, 5625 missed. Home Assistant's rule `test-coverage` asks for above 95 %. CI fails below **91 %**.

## How it was measured

- The whole suite in eight parts (`--splits 8`), as in `.github/workflows/tests.yml`, then `coverage combine`.
- Counted: the integration. Not counted: `tests/`, `scripts/`, `tools/`.
- CI used to count the test files too. They load under another module name, so they read as never run, and the total came out as 26 %. The job now leaves them out.

## The twenty least covered modules

| Module | Statements | Missed | Covered |
|---|---:|---:|---:|
| `dashboard_generator.py` | 2 | 2 | 0.0 % |
| `coordinator/ledger_backfill.py` | 37 | 23 | 37.8 % |
| `utils/helpers.py` | 41 | 24 | 41.5 % |
| `features/dashboard_generator.py` | 192 | 64 | 66.7 % |
| `coordinator/night_backfill.py` | 118 | 38 | 67.8 % |
| `__init__.py` | 2989 | 771 | 74.2 % |
| `features/load_device_discovery.py` | 423 | 102 | 75.9 % |
| `coordinator/recorder_history.py` | 64 | 15 | 76.6 % |
| `button.py` | 67 | 15 | 77.6 % |
| `coordinator/repair_issues.py` | 748 | 163 | 78.2 % |
| `coordinator/analytics_cycle.py` | 533 | 116 | 78.2 % |
| `devices/power_setpoint.py` | 213 | 44 | 79.3 % |
| `coordinator/battery_adapters/deye.py` | 948 | 194 | 79.5 % |
| `coordinator/charger_adapters/wallbox.py` | 88 | 17 | 80.7 % |
| `coordinator/notifications.py` | 520 | 98 | 81.2 % |
| `features/shed_ledger.py` | 160 | 30 | 81.2 % |
| `coordinator/distance_units.py` | 23 | 4 | 82.6 % |
| `utils/device_fields.py` | 12 | 2 | 83.3 % |
| `utils/translate.py` | 31 | 5 | 83.9 % |
| `cleanup.py` | 260 | 40 | 84.6 % |

## The five with the most missed statements

| Module | Statements | Missed | Covered |
|---|---:|---:|---:|
| `__init__.py` | 2989 | 771 | 74.2 % |
| `coordinator/coordinator.py` | 6725 | 736 | 89.1 % |
| `devices/base.py` | 2350 | 211 | 91.0 % |
| `coordinator/battery_adapters/deye.py` | 948 | 194 | 79.5 % |
| `coordinator/repair_issues.py` | 748 | 163 | 78.2 % |
