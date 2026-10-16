"""`pip install -e .` alone must install everything the app imports at runtime (the deployment
guide relies on it): pyproject.toml and requirements.txt list the same runtime packages."""
import re
from pathlib import Path

import pytest

tomllib = pytest.importorskip("tomllib")
ROOT = Path(__file__).resolve().parents[2]
DEV_ONLY = {"pytest"}


def names(specs):
    return {re.split(r"[<>=!~\[ ;]", s.strip(), maxsplit=1)[0].lower() for s in specs if s.strip()}


def test_pyproject_lists_every_runtime_requirement():
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    reqs = [ln for ln in (ROOT / "requirements.txt").read_text(encoding="utf-8").splitlines()
            if ln.strip() and not ln.lstrip().startswith("#")]
    assert names(project["dependencies"]) == names(reqs) - DEV_ONLY
    assert names(project["optional-dependencies"]["dev"]) == DEV_ONLY
