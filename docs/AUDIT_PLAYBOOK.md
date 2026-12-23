# Audit playbook

How to check an old module and make it better. First make visible what the module does (no change in behaviour). Change the logic weeks later, when the new readings show what to change.

Two audits worked this way: the tariff classifier ([#359](https://github.com/traktore-org/sem-community/issues/359)) and the forecast tracker ([#416](https://github.com/traktore-org/sem-community/issues/416)).

## Which module

[AUDIT_BACKLOG.md](AUDIT_BACKLOG.md) ranks modules by size, age and number of decision branches. Make it again with a newer date:

```bash
python3 tools/audit_candidates.py --since 2026-10-01
python3 tools/audit_candidates.py --print-only --top 30
```

Open an issue with the *Module audit* template.

## Step 1: What does it do on a live system

Look at how the module really behaves:

| What | Where |
|---|---|
| State and reasons | `solar_energy_management.diagnose` with the matching `section`, or the diagnostics download |
| The layers of a cycle | [SEM_TRACE.md](SEM_TRACE.md) |
| Attributes | Developer tools › States, `sensor.sem_<name>` |
| Command changes | The decision log: Decisions today, or the logbook |
| Stored state | `.storage/solar_energy_management_*` on the test system |

Copy it into the issue as it is, with real times.

Look for:

- which branches run often, and which never;
- values that always sit at a limit;
- records with `unknown` or `None`;
- values taken at the wrong time of day;
- old records without fields the code writes today.

## Step 2: Read the module

For each decision branch, ask:

1. Can it fail without a sign: no log, no error, nothing on a screen?
2. Can the value it tests be old, or a fallback for a dark sensor?
3. Does a limit or a default hide a real signal?
4. Does stored state keep a meaning that has changed?
5. Does it follow the [decision records](adr/README.md) on direction, units, and fleet or single charger, or does it have its own copy?
6. Does Home Assistant already have this figure? Then the module may not need to work it out.
7. Is it a known kind of fault? See [BUG_CLASSES.md](BUG_CLASSES.md).

## Step 3: Make it visible (ship this first)

Only add. Change no behaviour.

**An attribute that names the branch.** Look at `classifier_path`, `dampening_path` and `correction_path` in `sensor.py`. Set one word on every branch in the module:

```python
if cold_start:
    self._path = "cold_start"
    return DEFAULT
self._path = "live_blend"
result = compute()
clamped = max(LO, min(HI, result))
if clamped != result:
    self._path += "+clamped"
return clamped
```

- Add the values that drove the branch, if they help.
- An attribute that changes each cycle must not be recorded. Add it to `_unrecorded_attributes` in `sensor.py`.

**A stored record that grows.** Look at `DailyForecastRecord` in `coordinator/forecast_tracker.py`. A new field is `Optional` with default `None`, and is read back with `record.get("field")`. Then "never recorded" and "zero" stay two things, and old records still load.

**A changed config entry.** Add a step to `async_migrate_entry` in `__init__.py` and raise the version in `config_flow.py`. Raise `MINOR_VERSION` when an older SEM can still read the entry; a higher `VERSION` stops the user from going back. Test it in `tests/test_config_flow_migration.py`.

## Step 4: Checks

1. The new tests, then the whole suite, `ruff` and the strict types ([CONTRIBUTING.md](../CONTRIBUTING.md)).
2. [Replay](REPLAY.md), when the module takes part in a decision.
3. A review by someone who did not write it.
4. A run on a test system in observer mode: the attributes are there, with values.

## Step 5: Wait

Two to four weeks. Then look at the new attributes. Which branches never run? Which run far more than expected? Which limits are hit often?

## Step 6: Change the logic

- One change at a time, each easy to take back.
- A test per change that fails on the old code.
- Name the issue, and the source of the idea, in the commit.
- Write a decision record in [adr/](adr/README.md) only if it sets a new rule for the code.

## Step 7: Close

The issue closes when the readings are live and either a change shipped, or the result is "it works as it should".

## Do not

- Change behaviour before you can see it.
- Move a limit because values hit it. The limit may be doing its job.
- Remove a limit or a floor before you know why it is there: `git log --all -S "<constant>"`.
- Put changes to several modules' logic in one release.
- Trust unit tests alone for a value that goes to a device. A mock takes any number, a device may not. Example: a charger's library refused an energy target below 1 kWh without an error (#553). Set the value once on real hardware and read it back.
