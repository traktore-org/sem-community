# Test coverage (internal note)

Internal note, not user documentation. Measured on 31.12.2026 on branch `feature/1523-coverage`, Home Assistant 2026.12.2.

**95.82 %** of the integration's lines run in the test suite: 70529 of 73602 statements, 3073 missed. Home Assistant's rule `test-coverage` asks for above 95 %. CI fails below **95 %**.

On 23.12.2026 the figure was 91.95 %. 735 tests for paths the suite never ran brought it over the rule's line (`tests/test_1523_cov_*.py`).

## How it was measured

- The whole suite in one run with four workers and `--cov`, on the tree of the branch. CI measures the same suite in eight parts (`--splits 8`, `.github/workflows/tests.yml`) and adds them up with `coverage combine`; its figure is the one that is judged.
- Counted: the integration. Not counted: `tests/`, `scripts/`, `tools/`.
- CI used to count the test files too. They load under another module name, so they read as never run, and the total came out as 26 %. The job now leaves them out.
- A run without `pytest-xdist` reads too low: modules loaded before the measure starts count as never run. Always measure with `-n`.

## The twenty least covered modules

| Module | Statements | Missed | Covered |
|---|---:|---:|---:|
| `button.py` | 68 | 15 | 77.9 % |
| `coordinator/distance_units.py` | 23 | 4 | 82.6 % |
| `utils/device_fields.py` | 12 | 2 | 83.3 % |
| `cleanup.py` | 260 | 40 | 84.6 % |
| `entity_sweep.py` | 49 | 7 | 85.7 % |
| `coordinator/retention.py` | 42 | 6 | 85.7 % |
| `utils/translate.py` | 37 | 5 | 86.5 % |
| `coordinator/curtailment.py` | 39 | 5 | 87.2 % |
| `coordinator/self_consumption.py` | 57 | 7 | 87.7 % |
| `coordinator/heat_cost_view.py` | 58 | 7 | 87.9 % |
| `coordinator/own_step.py` | 119 | 14 | 88.2 % |
| `features/phase_shed.py` | 70 | 8 | 88.6 % |
| `persisted_flags.py` | 44 | 5 | 88.6 % |
| `coordinator/phase_current_discovery.py` | 55 | 6 | 89.1 % |
| `coordinator/price_signal.py` | 93 | 10 | 89.2 % |
| `select.py` | 273 | 29 | 89.4 % |
| `coordinator/battery_cycle.py` | 408 | 43 | 89.5 % |
| `coordinator/actuate.py` | 76 | 8 | 89.5 % |
| `switch.py` | 263 | 27 | 89.7 % |
| `coordinator/battery_diag.py` | 49 | 5 | 89.8 % |

## The five with the most missed statements

| Module | Statements | Missed | Covered |
|---|---:|---:|---:|
| `coordinator/coordinator.py` | 7136 | 453 | 93.7 % |
| `devices/base.py` | 2375 | 104 | 95.6 % |
| `features/device_registry.py` | 1461 | 104 | 92.9 % |
| `__init__.py` | 3013 | 90 | 97.0 % |
| `coordinator/energy_calculator.py` | 3143 | 90 | 97.1 % |

## What is left

Most of the 3073 missed statements are two-line `except` pairs inside the long cycle methods; each needs a full cycle with one fault injected. A few cannot run at all (a guard behind an earlier guard on the same value).
