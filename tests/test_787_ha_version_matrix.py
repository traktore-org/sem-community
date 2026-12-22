"""The CI matrix must vary Home Assistant, not just Python (#787).

For nineteen months every one of SEM's tests ran against Home Assistant
2025.1.4 while users ran 2026.8.x. Nobody noticed, because nothing said
out loud which HA the suite was actually exercising: the matrix listed
Python 3.12 and 3.13, both legs installed the same
``pytest-homeassistant-custom-component`` pin, and that pin — not the
matrix — chose the HA.

``phacc`` pins exactly one HA version per release and each release has a
Python floor, so the interpreter *is* the HA selector:

    pytest-homeassistant 2026.12.2  (py3.14+)  ->  homeassistant 2026.12.2  <- the hacs.json floor

(#1531) The floor is 2026.12 and its pin is Home Assistant's own plugin; the
0.13.375 -> HA 2026.10.4 rung and the retired phacc went with it.
(#1313) phacc is retired; 0.13.375 is its last release. HA 2026.12 and newer
are reached through Home Assistant's own plugin, ``pytest-homeassistant``,
which the matrix carries as ``plugin``. (#1491) The 0.13.356 -> HA 2026.8.2
rung went when the floor rose to 2026.10.

(#1298) Newer rungs share Python 3.14 with the floor, so the marker cannot
select them: the workflow matrix carries each pin as ``phacc`` and installs
it on top. The matrix is therefore keyed by HA (``ha:``) with the
Python and the optional pin in ``include:``; a ``# rung:`` line in the
requirements file says which HA that pin brings.

(#836) A third pin, 0.13.205 -> HA 2025.1.4, was dropped together with the
2025.1 floor: no SEM user has ever reported an HA below 2026.4, so that rung
verified a version nobody runs. (#1313) The 0.13.316 -> HA 2026.2.3 rung on
Python 3.13 went the same way when the floor rose to 2026.8.

This file pins the shape, not the numbers. It fails when a matrix leg has
no pin that applies to it (the leg would silently resolve to whatever pip
picks that day), when the pins collapse onto a single HA (the 2025→2026
blind spot, reopened), or when the HA version ``hacs.json`` promises to
support stops being one of the versions actually tested.

The numbers themselves live in ``tests/requirements_test.txt``, declared
next to the pin they describe. Bumping a pin without saying which HA it
brings fails here.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest


REPO = Path(__file__).resolve().parent.parent
WORKFLOW = REPO / ".github" / "workflows" / "tests.yml"
REQUIREMENTS = REPO / "tests" / "requirements_test.txt"
HACS = REPO / "hacs.json"

PHACC = "pytest-homeassistant-custom-component"


_LEG = re.compile(
    r'-\s*ha:\s*"(?P<ha>[^"]+)"\s*\n\s*python-version:\s*"(?P<py>[^"]+)"'
    # (#1313) `phacc` pins the retired plugin, `plugin` Home Assistant's own
    r'(?:\s*\n\s*(?:phacc|plugin):\s*"(?P<phacc>[^"]+)")?'
)


#: (#1313) Home Assistant's own test plugin, one release per HA version.
HA_PLUGIN = "pytest-homeassistant"


RELEASE_WORKFLOW = REPO / ".github" / "workflows" / "release.yml"


def _legs_with_pin_kind(workflow: Path) -> list[tuple[str, str, str | None, str | None]]:
    """``(ha, python, pin kind, pin)`` per leg of a workflow's HA matrix."""
    text = workflow.read_text(encoding="utf-8")
    m = re.search(r'ha:\s*\[([^\]]+)\]', text)
    assert m, f"no `ha: [...]` matrix found in {workflow.name}"
    block = text[m.end():]
    block = block[:block.find("steps:")]
    leg = re.compile(
        r'-\s*ha:\s*"([^"]+)"\s*\n\s*python-version:\s*"([^"]+)"'
        r'(?:\s*\n\s*(phacc|plugin):\s*"([^"]+)")?')
    return [mm.groups() for mm in leg.finditer(block)]


def test_1313_the_release_runs_the_same_legs_with_the_same_pins():
    """release.yml repeats the ladder. A leg that loses its pin there would
    install the floor HA under a newer label, and nothing else reads it."""
    assert _legs_with_pin_kind(RELEASE_WORKFLOW) == _legs_with_pin_kind(WORKFLOW)


def test_1531_the_retired_plugin_is_gone():
    """The two plugins cannot share a venv. A line for the retired one in
    the requirements file would break every install."""
    for raw in REQUIREMENTS.read_text(encoding="utf-8").splitlines():
        assert not raw.strip().startswith(PHACC), raw
    for workflow in (WORKFLOW, RELEASE_WORKFLOW):
        code = [ln for ln in workflow.read_text(encoding="utf-8").splitlines()
                if not ln.strip().startswith("#")]
        assert not any(f"{PHACC}==" in ln for ln in code), workflow.name


def test_1313_each_pin_kind_installs_its_own_plugin():
    """`plugin` must install Home Assistant's own plugin in both workflows:
    a pin the install step never reads pins nothing. (#1491: no leg carries
    a `phacc` pin any more; the floor's pin is in the requirements file.)"""
    for workflow in (WORKFLOW, RELEASE_WORKFLOW):
        text = workflow.read_text(encoding="utf-8")
        assert f'"{HA_PLUGIN}==${{{{ matrix.plugin }}}}"' in text, workflow.name


def _matrix_legs() -> list[tuple[str, str, str | None]]:
    """The test matrix legs of the Tests workflow: ``(ha, python, phacc)``.

    Parsed with a regex rather than a YAML loader: the workflow is full of
    ``${{ }}`` expressions and this only needs the first ``include:`` block.
    The assertion that the list is non-empty is what catches a parse that
    drifted.
    """
    text = WORKFLOW.read_text(encoding="utf-8")
    m = re.search(r'ha:\s*\[([^\]]+)\]', text)
    assert m, f"no `ha: [...]` matrix found in {WORKFLOW.name}"
    labels = re.findall(r'"([^"]+)"', m.group(1))
    block = text[m.end():]
    block = block[:block.find("steps:")]
    legs = [(g["ha"], g["py"], g["phacc"]) for g in
            (mm.groupdict() for mm in _LEG.finditer(block))]
    assert legs, f"no `include:` legs after the `ha:` matrix in {WORKFLOW.name}"
    assert [ha for ha, _, _ in legs] == labels, (
        f"the `ha:` list {labels} and the `include:` legs "
        f"{[ha for ha, _, _ in legs]} disagree in {WORKFLOW.name}"
    )
    return legs


def _matrix_python_versions() -> list[str]:
    return [py for _, py, _ in _matrix_legs()]


def _declared_pins() -> list[tuple[str, tuple[int, ...], str, str]]:
    """Every phacc pin in requirements_test.txt, with its marker and HA.

    Returns ``(version, python_floor, marker_op, ha_version)`` per line.
    ``# rung:`` lines (pins the workflow matrix carries, #1298) are read by
    ``_rung_pins`` instead.
    The HA version is read from a trailing ``# -> homeassistant X.Y.Z``
    comment on the same line — the pin and the thing it actually selects
    have to be written down together or the next reader learns nothing.
    """
    out = []
    for raw in REQUIREMENTS.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        # (#1531) the floor's pin is Home Assistant's own plugin; the retired
        # one is still read, so an old line cannot hide here unjudged
        if not line.startswith(HA_PLUGIN):
            continue
        ver = re.search(
            rf"(?:{re.escape(PHACC)}|{re.escape(HA_PLUGIN)})==([\d.]+)", line)
        marker = re.search(r'python_version\s*(>=|==|<)\s*"([\d.]+)"', line)
        ha = re.search(r"->\s*homeassistant\s+([\d.]+)", line)
        assert ver, f"phacc line without an exact pin: {raw}"
        assert marker, (
            f"phacc pin without a python_version marker: {raw}\n"
            "Every pin must say which interpreter it applies to, or a "
            "matrix leg resolves to whatever pip feels like."
        )
        assert ha, (
            f"phacc pin without a `# -> homeassistant X.Y.Z` note: {raw}\n"
            "The pin selects the HA under test. Write down which one."
        )
        floor = tuple(int(p) for p in marker.group(2).split("."))
        out.append((ver.group(1), floor, marker.group(1), ha.group(1)))
    assert out, f"no {HA_PLUGIN} pin found in {REQUIREMENTS.name}"
    return out


def _rung_pins() -> dict[str, str]:
    """``# rung: <plugin>==X  # -> homeassistant Y`` lines: pin -> HA.

    The plugin is the retired one or Home Assistant's own (#1313)."""
    out = {}
    for raw in REQUIREMENTS.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line.startswith("# rung:"):
            continue
        ver = re.search(
            rf"(?:{re.escape(PHACC)}|{re.escape(HA_PLUGIN)})==([\d.]+)", line)
        ha = re.search(r"->\s*homeassistant\s+([\d.]+)", line)
        assert ver and ha, (
            f"a `# rung:` line must name the pin and its HA: {raw}"
        )
        out[ver.group(1)] = ha.group(1)
    return out


def _ha_for(python_version: str, phacc: str | None = None) -> str | None:
    """Which HA a given matrix leg installs: its own pin, or the marker."""
    if phacc is not None:
        return _rung_pins().get(phacc)
    py = tuple(int(p) for p in python_version.split("."))
    for _ver, floor, op, ha in _declared_pins():
        if op == ">=" and py >= floor:
            return ha
        if op == "==" and py == floor:
            return ha
        if op == "<" and py < floor:
            return ha
    return None


def test_every_matrix_leg_has_a_pin_that_applies_to_it():
    """A leg with no matching marker installs an unpinned HA."""
    unpinned = [ha for ha, py, phacc in _matrix_legs()
                if _ha_for(py, phacc) is None]
    assert not unpinned, (
        "These CI matrix legs have no phacc pin that applies to them — no "
        "python_version marker matches and no `# rung:` line declares their "
        f"`phacc` — so pip picks the HA for them: {unpinned}. Add a pin in "
        f"{REQUIREMENTS.name}."
    )


def _installed(ha: str, py: str, phacc: str | None) -> str | None:
    """The HA a leg really runs: the one its pin brings."""
    return _ha_for(py, phacc)


def test_1298_every_leg_is_labelled_by_the_ha_it_installs():
    """The check name is the HA version. A leg labelled 2026.10 that installs
    2026.8 is the #787 blind spot with a better name."""
    wrong = [(ha, _installed(ha, py, phacc)) for ha, py, phacc in _matrix_legs()
             if _installed(ha, py, phacc) is not None
             and not _installed(ha, py, phacc).startswith(ha + ".")]
    assert not wrong, (
        f"matrix legs whose `ha:` label is not the HA they install: {wrong}"
    )


def test_1298_the_version_prod_runs_is_a_rung():
    """The newest rung follows the HA on PROD. (No live read here — the test
    must not reach the dev box.) PROD runs 2026.12; that rung uses Home
    Assistant's own test plugin (#1313)."""
    covered = {_installed(ha, py, phacc) for ha, py, phacc in _matrix_legs()} - {None}
    newest = max(covered, key=lambda v: tuple(int(p) for p in v.split(".")))
    assert newest.startswith("2026.12."), (
        f"the newest HA under test is {newest}; expected 2026.12.x, the HA "
        "PROD runs (#1313). Bump the PROD rung when PROD moves."
    )


def test_the_matrix_varies_home_assistant_not_only_python():
    """The #787 bug itself: two legs, one HA, nineteen months unnoticed.

    (#1531) One leg is honest: the floor rose to 2026.12, the newest Home
    Assistant there is. Two or more legs must each install their own."""
    versions = _matrix_python_versions()
    covered = {_ha_for(py, phacc) for _, py, phacc in _matrix_legs()} - {None}
    assert len(covered) == len(versions), (
        f"The CI matrix runs {versions} but every leg installs the same Home "
        f"Assistant ({covered}). Varying the interpreter against a fixed HA "
        "is the axis that matters least — SEM breaks on HA API drift, not on "
        "Python minor versions. Give at least one leg a newer phacc pin."
    )


def test_the_supported_floor_is_a_version_we_actually_test():
    """`hacs.json` is a promise. Test the version it promises."""
    floor = json.loads(HACS.read_text(encoding="utf-8"))["homeassistant"]
    covered = {_ha_for(py, phacc) for _, py, phacc in _matrix_legs()} - {None}

    def parts(v):
        return tuple(int(p) for p in v.split("."))

    # A pin of 2026.8.2 satisfies a declared floor of 2026.8.0: same release
    # line, patch-level ahead. A floor of 2026.7 with nothing tested at
    # 2026.7 does not.
    assert any(parts(c)[:2] == parts(floor)[:2] and parts(c) >= parts(floor)
               for c in covered), (
        f"hacs.json promises Home Assistant {floor} but CI tests {sorted(covered)}. "
        "Either test the floor or stop promising it."
    )


def test_the_newest_tested_ha_is_not_a_year_behind():
    """The drift itself, bounded.

    Not 'must equal the newest HA' — that would fail every month on the
    upstream release cadence, and a gate that reddens by itself gets
    muted. This fails only when the newest HA under test falls a full
    year behind the newest phacc pin we have declared, which is the
    slope #787 was filed about.
    """
    declared = [ha for *_, ha in _declared_pins()] + list(_rung_pins().values())
    newest_declared = max(tuple(int(p) for p in ha.split(".")) for ha in declared)
    covered = {_ha_for(py, phacc) for _, py, phacc in _matrix_legs()} - {None}
    if not covered:
        pytest.skip("covered by test_every_matrix_leg_has_a_pin_that_applies_to_it")
    newest_tested = max(tuple(int(p) for p in c.split(".")) for c in covered)

    # HA versions are YEAR.MONTH.PATCH.
    months_behind = (newest_declared[0] - newest_tested[0]) * 12 + (
        newest_declared[1] - newest_tested[1]
    )
    assert months_behind < 12, (
        f"The newest HA any CI leg installs is {newest_tested}, but "
        f"{REQUIREMENTS.name} declares a pin for {newest_declared} — "
        f"{months_behind} months of API drift that no test ever sees. "
        "Add the matrix leg that uses it."
    )


def test_836_every_workflow_runs_the_same_ladder():
    """(#844) The ladder is a claim about which HA versions SEM supports, so
    EVERY workflow that runs the suite has to agree on it.

    #836 removed the 3.12 rung and raised the floor, and swept tests.yml, the
    pins, hacs.json, README, SETUP_GUIDE, CONTRIBUTING and this file — but not
    release.yml, which kept a 3.12 leg. Nothing noticed until the
    v2.0.0-beta.16 release ran it and the leg could not resolve its
    dependencies (the phacc pins now require >= 3.13).

    A per-file sweep is only as good as the list of files. This asserts the
    property instead.

    Scope is deliberately narrow: only workflows that INSTALL
    ``requirements_test.txt``. lint.yml pins Python 3.12 and is perfectly
    correct to — it installs ruff and nothing else, and ruff does not care
    which Home Assistant SEM supports. An earlier draft of this test flagged
    it, which would have meant "fixing" a file that was never broken.
    """
    import re
    from pathlib import Path

    wf_dir = Path(__file__).resolve().parent.parent / ".github" / "workflows"
    supported = {"3.14"}
    offenders = {}
    for wf in sorted(wf_dir.glob("*.yml")):
        text = wf.read_text()
        if "requirements_test.txt" not in text:
            continue                      # does not depend on the HA pins
        for line in text.splitlines():
            stripped = line.strip()
            if stripped.startswith("#") or "python-version:" not in stripped:
                continue
            named = set(re.findall(r'"(\d+\.\d+)"', stripped))
            stale = named - supported
            if stale:
                offenders.setdefault(wf.name, set()).update(stale)
    assert not offenders, (
        f"workflow(s) name a Python the dependency pins cannot satisfy: "
        f"{ {k: sorted(v) for k, v in offenders.items()} }. "
        "tests/requirements_test.txt requires >= 3.14 since #1313 — a leg on "
        "anything older fails at pip install, not at a test (#844)."
    )


def test_791_835_every_rung_is_blocking():
    """(#791, #835) EVERY rung must block. No continue-on-error at all.

    This used to assert the opposite for 3.13 — that its exemption was
    present — on the theory that a "pytest-asyncio pin" was still owed. That
    diagnosis was wrong (phacc pins pytest-asyncio itself, exactly), and the
    exemption is what made the wrongness survive: the rung never passed once
    in its entire life and the board stayed green throughout, because a rung
    that cannot fail is a rung nobody reads. #835 fixed the real cause — a
    sync upstream fixture that pytest-asyncio 1.3.0 leaves without a current
    event loop — so the exemption is gone and this test now guards its
    absence.
    """
    from pathlib import Path
    wf = (
        Path(__file__).resolve().parent.parent
        / ".github" / "workflows" / "tests.yml"
    ).read_text()
    offending = [
        line.strip() for line in wf.splitlines()
        if "continue-on-error" in line and not line.strip().startswith("#")
    ]
    assert not offending, (
        "a rung has been made non-blocking again: "
        f"{offending}. Every rung in the ladder must be able to fail the "
        "board, or the HA version it covers is untested in practice (#787)."
    )


def test_1313_the_own_plugin_rung_matches_its_ha():
    """Home Assistant's own plugin is versioned like HA: a rung line that
    says ``pytest-homeassistant==X -> homeassistant Y`` with X != Y is a typo."""
    for raw in REQUIREMENTS.read_text(encoding="utf-8").splitlines():
        m = re.search(rf"# rung: {re.escape(HA_PLUGIN)}==([\d.]+)\s+# -> homeassistant ([\d.]+)", raw)
        if m:
            assert m.group(1) == m.group(2), raw


def test_1313_no_test_names_a_plugin():
    """Tests reach the plugin through tests/ha_plugin.py, so a rung can sit
    on either plugin. An import by name breaks the rung on the other one."""
    tests = Path(__file__).resolve().parent
    named = re.compile(r"^\s*(?:from|import)\s+pytest_homeassistant(?:_custom_component)?\b", re.M)
    offenders = sorted(p.name for p in tests.rglob("*.py")
                       if named.search(p.read_text(encoding="utf-8")))
    assert not offenders, (
        f"import test helpers from tests/ha_plugin.py, not from a plugin: {offenders}"
    )


# (21.12.2026) Home Assistant runs with its own pins, package_constraints.txt.
# CI installed without them, pip took habluetooth 10.0.1 where HA 2026.10.4
# pins 7.1.2, and every test errored at setup on a patch of a function that
# release removed.
PIN_CHECK = REPO / "scripts" / "check_ha_pins.py"


def _load_pin_check():
    import importlib.util

    spec = importlib.util.spec_from_file_location("check_ha_pins", PIN_CHECK)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_every_install_runs_under_home_assistants_own_pins():
    """Both workflows install again under HA's pins, then run the check,
    and every rung's install line goes through the same requirement list."""
    for workflow in (WORKFLOW, RELEASE_WORKFLOW):
        text = workflow.read_text(encoding="utf-8")
        assert "with_name('package_constraints.txt')" in text, workflow.name
        assert 'pip install -r "$REQS" -c "$HA_PINS"' in text, workflow.name
        assert 'scripts/check_ha_pins.py" "$HA_PINS"' in text, workflow.name
        pinned = text.index('pip install -r "$REQS" -c "$HA_PINS"')
        checked = text.index('scripts/check_ha_pins.py" "$HA_PINS"')
        assert pinned < checked, f"{workflow.name}: check before the pinned install"
        plain = [line.strip() for line in text.splitlines()
                 if re.match(r"\s*pip install -r ", line)]
        assert plain == ['pip install -r "$REQS"',
                         'pip install -r "$REQS" -c "$HA_PINS"'], (workflow.name, plain)


def test_the_pin_check_names_a_package_off_its_pin(tmp_path, capsys):
    """A real installed package pinned at another version fails the check by
    name; its own version, a marker line and a package not installed pass."""
    from importlib import metadata

    check = _load_pin_check()
    have = metadata.version("pytest")
    good = tmp_path / "good.txt"
    good.write_text(
        "# comment\n"
        f"pytest=={have}\n"
        "pytest==0.0.1; python_version < '3.0'\n"
        "no-such-package-sem==1.0\n"
        "certifi>=2021.5.30\n",
        encoding="utf-8",
    )
    assert check.main(["check_ha_pins.py", str(good)]) == 0

    bad = tmp_path / "bad.txt"
    bad.write_text("Pytest==0.0.1\nno-such-package-sem==1.0\n", encoding="utf-8")
    assert check.main(["check_ha_pins.py", str(bad)]) == 1
    err = capsys.readouterr().err
    assert f"pytest: installed {have}, Home Assistant pins 0.0.1" in err
    assert "no-such-package-sem" not in err


def test_the_pin_check_refuses_a_file_with_no_pins(tmp_path):
    """A wrong path or an empty file is not "everything matches"."""
    check = _load_pin_check()
    empty = tmp_path / "empty.txt"
    empty.write_text("# nothing\ncertifi>=2021.5.30\n", encoding="utf-8")
    assert check.main(["check_ha_pins.py", str(empty)]) == 1
