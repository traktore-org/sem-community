#!/usr/bin/env python3
"""sem-score (#1614) — SEM's bill against the best possible, on recorded days.

    scripts/sem_score.py --config ~/sem-replay-corpus/config-prod.json \
        [--tree /home/sem/sem-1234] [--corpus ~/sem-replay-corpus] \
        [--shapes two_rates,hourly] [--report out.json]

Copies ``--tree`` (default: this tree) to a package folder and runs
``tools/replay/score.py`` there. The score code itself always comes from
THIS tree, so an older branch can be scored too. Offline and read-only.
What the three bills are, and what is not judged yet: see that module.
"""
from __future__ import annotations

import hashlib
import os
import subprocess
import sys
from pathlib import Path

TOOL_TREE = Path(__file__).resolve().parent.parent
PY = os.environ.get("SEM_PY", os.path.expanduser("~/.venvs/sem-31412/bin/python"))
LAYOUTS = Path(os.environ.get("SEM_REPLAY_LAYOUTS",
                              os.path.expanduser("~/claude-jobs/replay-layouts")))
PKG = "custom_components/solar_energy_management"
#: the files of the score itself, laid over the tree under test
OWN = ("tools/replay/score.py", "tools/replay/score_holds.py",
       "analytics/simulation/best_bill.py")


def layout(tree: Path) -> Path:
    root = LAYOUTS / f"score-{hashlib.sha1(str(tree).encode()).hexdigest()[:8]}"
    dst = root / PKG
    dst.mkdir(parents=True, exist_ok=True)
    subprocess.run(["rsync", "-a", "--delete", "--exclude=.git",
                    "--exclude=node_modules", "--exclude=.claude",
                    "--exclude=graphify-out", f"{tree}/", f"{dst}/"], check=True)
    for rel in OWN:
        subprocess.run(["rsync", "-a", str(TOOL_TREE / rel), str(dst / rel)],
                       check=True)
    return root


def main() -> int:
    args = sys.argv[1:]
    tree = TOOL_TREE
    if "--tree" in args:
        i = args.index("--tree")
        tree = Path(args[i + 1]).expanduser().resolve()
        del args[i:i + 2]
    if not (tree / "manifest.json").is_file():
        print(f"sem-score: {tree} is not a SEM tree", file=sys.stderr)
        return 2
    root = layout(tree)
    return subprocess.run(
        [PY, "-m", f"{PKG.replace('/', '.')}.tools.replay.score", *args],
        cwd=root, env={**os.environ, "PYTHONPATH": str(root)}).returncode


if __name__ == "__main__":
    raise SystemExit(main())
