# Contributing to SEM

Thank you for helping with Solar Energy Management.

- [Report a bug](#report-a-bug)
- [Test your hardware](#test-your-hardware)
- [Send a pull request](#send-a-pull-request)
- [What belongs in SEM](#what-belongs-in-sem)
- [Development Setup](#development-setup)
- [Checks](#checks)
- [The four-layer test pyramid](#the-four-layer-test-pyramid)
- [Dashboard, cards and translations](#dashboard-cards-and-translations)
- [Adding a charger or inverter brand](#adding-a-charger-or-inverter-brand-814)
- [Multi-charger code](#multi-charger-code)
- [Branches and releases](#branches-and-releases)

## Report a bug

1. Look at the [open issues](https://github.com/traktore-org/sem-community/issues) first.
2. Give your Home Assistant version, SEM version, inverter and charger.
3. Say what you expected and what happened.
4. Add the diagnostics download: **Settings › Devices & services › SEM › ⋮ › Download diagnostics**. Private data is removed from it.

An AI assistant in Home Assistant can prepare the report for you. See [docs/AI_ASSISTANTS.md](docs/AI_ASSISTANTS.md).

For a wish, say what you want to reach, not only the solution. Questions go to [Discussions](https://github.com/traktore-org/sem-community/discussions).

## Test your hardware

This helps most. SEM supports more devices than its makers own. [SUPPORTED_HARDWARE.md](docs/SUPPORTED_HARDWARE.md) says which ones an owner has confirmed.

1. Install SEM. A new install only watches and moves nothing.
2. Go through the setup.
3. Tell us: did SEM find your devices? Are the readings and their directions right?

## Send a pull request

1. Fork the repo and make a branch `feature/<name>`.
2. Make your change, with a test that fails without it.
3. Run the [checks](#checks).
4. Add a line to `[Unreleased]` in `CHANGELOG.md`. At most 25 words.
5. Update the docs if a user sees the change.
6. Open the pull request against `develop`, not `main`.

What happens then:

- An automatic review checks the rules in the pull request template. It asks for changes with file and line, or approves.
- A person decides about the merge. An approval is not a merge.
- Before a stable release, new features wait. They get the label `parked: feature freeze`. Bug fixes do not wait.
- The checks of a first pull request start only after a maintainer allows it. That is GitHub's rule.

## What belongs in SEM

**SEM decides, Home Assistant measures.** Before you build something, ask:

- Does Home Assistant have it? Use that.
- Does it talk to a device beyond one action call? Then it belongs in that device's integration.
- Is it a decision, or a figure a decision needs that Home Assistant lacks? Then it is SEM's.

Read [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) for the three layers and where a change goes. A choice worth remembering gets a page in [docs/adr/](docs/adr/README.md).

Also:

- No new dependencies.
- New settings go on the dashboard, not only in the options pages.
- SEM's directions are fixed: grid + is export, battery + is charging. Never turn a sensor around without looking at its source ([ADR 0003](docs/adr/0003-sign-convention-boundary.md)).
- A device command goes through the one write of its layer. Observer mode must hold it back.

## Development Setup

You need Python 3.14.

```bash
git clone https://github.com/traktore-org/sem-community.git
cd sem-community
pip install -r tests/requirements_test.txt
```

**Run the tests from a copy, not from the repo.** The repo's `select.py` hides Python's own module of that name, so `pytest` in the repo fails. Make the folder layout Home Assistant uses:

```bash
rsync -a --delete --exclude=.git --exclude=node_modules \
  ./ /tmp/ha-config/custom_components/solar_energy_management/
cd /tmp/ha-config && PYTHONPATH=/tmp/ha-config \
  python3 -m pytest custom_components/solar_energy_management/tests/ -q
```

Copy it to a test system:

```bash
rsync -av --delete --exclude='__pycache__' --exclude='.git' --exclude=node_modules \
  ./ your-ha:/config/custom_components/solar_energy_management/
```

## Checks

These run on every pull request. All must be green before a merge.

| Check | Run it yourself |
|---|---|
| Tests on Home Assistant 2026.12, Python 3.14 | see above |
| Card tests | `cd dashboard/card && npm test` |
| Lint | `pip install ruff==0.16.3 && ruff check .` |
| Strict types | `pip install mypy==2.5.0 && python scripts/check_strict_types.py` |
| Hassfest and HACS validation | on GitHub only |
| Test coverage | on GitHub; the job names the minimum |

**One Home Assistant version.** SEM needs the version in `hacs.json`, and the tests run on it. Home Assistant ships its own test plugin, `pytest-homeassistant`, one release per version. `tests/requirements_test.txt` pins it. Import helpers from `tests/ha_plugin.py`, never from the plugin by name:

```python
from custom_components.solar_energy_management.tests.ha_plugin import MockConfigEntry
```

To test a newer Home Assistant too, add a leg with its `plugin` version to `tests.yml` and `release.yml` and a `# rung:` line to `tests/requirements_test.txt`. The new check must be made a required one on `develop` and `main`. Every version tested must be able to fail the pull request (`tests/test_787_ha_version_matrix.py`).

**Strict types.** Every module passes mypy with the settings Home Assistant uses for its strict integrations. No module is excused, and none may be added. Do not run mypy in the repo; the script makes the right folder layout first.

**Lint.** `ruff.toml` says which rules run and why the others do not. There is no formatter. Rules that only SEM knows are tests: `tests/test_*_lint.py` and `tests/test_*_astguard.py`. When ruff and such a test disagree, the test wins.

**Lists that only shrink.** Files like `tests/option_surface_baseline.json` hold a count that may go down, not up. `python3 scripts/ratchet_report.py` shows them all. To let one grow, write the reason in `tests/<baseline>.loosen` as the test asks.

**Quality list.** `quality_scale.yaml` compares SEM with Home Assistant's quality rules. Change a rule to `done` only when the code says so.

**Known kinds of faults.** Before you fix a bug, look in [docs/BUG_CLASSES.md](docs/BUG_CLASSES.md) for its kind, and check the other places it names.

## The four-layer test pyramid

Each layer finds other faults. [ADR 0007](docs/adr/0007-real-hass-test-framework.md) says how to choose.

| Layer | Where | Finds | Time |
|---|---|---|---|
| **Unit tests** | `tests/test_*.py` with a mock `hass` | Faults in logic and sums | seconds |
| **Scenarios** | `tests/scenarios/*.yaml`, run by `tests/scenario_harness.py` | A decision that does not reach the device; a real case that must not come back | under a second each |
| **Real Home Assistant** | tests with the `hass` fixture, such as `tests/test_setup_entry_smoke.py` | Setup, unload, reload, entities | up to half a minute each |
| **Live tests** | `tests/live/*.sh` | Time limits, restarts, real entities | minutes |

- **A scenario** has a `config:` block, an `ev_chargers:` block (two or more for several chargers), a `timeline:` of readings that hold until they change, and an `expect:` block. Example: `tests/scenarios/2026-05-28_surplus_leak.yaml`.
- **Live tests** run against a test system. They refuse to change a production system. See `tests/live/README.md`.
- **Replay** runs a branch on recorded days: [docs/REPLAY.md](docs/REPLAY.md). It is needed for a change in logic.

## Dashboard, cards and translations

1. Edit the card in `dashboard/card/src/`. [docs/UI_PATTERNS.md](docs/UI_PATTERNS.md) says how it should look.
2. Build: `cd dashboard/card && npm run build`. Commit `dashboard/card/dist/sem-cards.js`.
3. The layout of the screens is in `dashboard/sem_next_template.yaml`.
4. Text is in `dashboard/translations.json`, in 16 languages. After a change run `python3 scripts/regenerate_localize.py`. Never edit `dashboard/card/sem-localize*.js`.
5. Names of entities, setup pages and Repairs are in `strings.json` and in every file of `translations/`.
6. On the test system, restart Home Assistant and run the `generate_dashboard` action.

## Adding a charger or inverter brand (#814)

SEM adds no code for one brand. The crawler in `hardware_detection.py` reads what an integration offers and looks for roles.

1. **A row in `consts/hardware_matrix.py`**: brand, integration, way of control or directions, and an honest status. `requested` names the issue. `implemented` has code and tests. `tested-live` names the owner or system that confirmed it. Then run `python3 scripts/generate_hardware_doc.py`; it writes `docs/SUPPORTED_HARDWARE.md`.
2. **Does the crawler find it?** If not, teach it the role: words in `consts/role_lexicon.py`, rules in `read_charger_roles`. For a charger with other names only, a row in `_BRAND_HINTS` is enough. A new `_discover_<brand>` function fails a test.
3. **A test.** Inverters: `tests/test_split_grid_integration.py`. Chargers: the detection tests, or `tests/integrations_rig/` with the integration's real output. Never guess a direction. Without a reading from an owner the row stays `requested`.

Users see what was found under **System › Detected hardware**, and in the diagnostics.

**Which brand next?** `consts/integration_roster.py` is a generated list of energy integrations with their number of installs. It is not a list of supported devices, and no row in it says anything about SEM.

```bash
python3 scripts/crawl_integration_roster.py --refresh --write --baseline
python3 scripts/crawl_integration_roster.py --backlog
```

## Multi-charger code

Read [docs/MULTI_CHARGER.md](docs/MULTI_CHARGER.md) before you change code that runs per charger. In short:

1. Read this charger's power with `_this_charger_power`, never the total `power.ev_power`.
2. New per-charger state goes in [`coordinator/per_charger_context.py`](coordinator/per_charger_context.py).

## Branches and releases

- `main`: stable releases only.
- `develop`: a beta is made from it once a day, when there is something new.
- `feature/*`: work in progress.

So a merge into `develop` reaches beta users within a day. A change is ready when all four are true:

1. **Green.** All checks pass on the merged result.
2. **Documented.** It has a line in `[Unreleased]`. No beta is made while that section is empty.
3. **Seen working.** A change to entities, setup or device control ran on a real Home Assistant.
4. **Whole, or without effect.** Unfinished work may merge only if it does nothing until a user turns it on. A feature that acts halfway never merges.

If one is missing, the work stays on its branch. No beta is made while the checks are red. Stable releases are made by hand, after owners have confirmed the fixes.

## Questions?

Open a [discussion](https://github.com/traktore-org/sem-community/discussions) or ask in the [Home Assistant community](https://community.home-assistant.io/t/solar-energy-management-sem-smart-solar-ev-battery-orchestration/1003701).
