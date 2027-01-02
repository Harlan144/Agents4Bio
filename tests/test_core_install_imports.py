"""Contributor commands must run on a core install (`pip install -e .`) without the [datasets] extra."""

from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys

REPO_ROOT = Path(__file__).resolve().parents[1]

_BLOCKED = ("numpy", "scipy", "pandas", "openpyxl", "pyarrow", "statsmodels", "pydeseq2", "jinja2")

_PROBE = f"""
import importlib.abc
import sys

BLOCKED = {_BLOCKED!r}

class _Block(importlib.abc.MetaPathFinder):
    def find_spec(self, name, path=None, target=None):
        if name.split(".")[0] in BLOCKED:
            raise ModuleNotFoundError(f"No module named {{name!r}}")
        return None

sys.meta_path.insert(0, _Block())

import a4b.paper_check_v02
import a4b.prep_paper
import a4b.submit
from a4b.cli import main

for argv in (["prep-paper", "--help"], ["check-paper", "--help"], ["submit", "--help"], ["submit-api", "--help"]):
    try:
        main(argv)
    except SystemExit:
        pass

leaked = sorted(m for m in sys.modules if m.split(".")[0] in BLOCKED)
assert not leaked, leaked
print("core-ok")
"""


def test_contributor_commands_import_without_datasets_extra() -> None:
    env = dict(os.environ)
    env["PYTHONPATH"] = str(REPO_ROOT / "src") + os.pathsep + env.get("PYTHONPATH", "")
    proc = subprocess.run(
        [sys.executable, "-c", _PROBE],
        capture_output=True,
        text=True,
        cwd=REPO_ROOT,
        env=env,
        timeout=120,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr[-4000:]
    assert "core-ok" in proc.stdout
