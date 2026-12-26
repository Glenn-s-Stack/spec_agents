"""Release 0.13.0: both version strings agree and the modules apps rely on import."""

import importlib
import tomllib
from pathlib import Path

import pytest

import spec_agents

PYPROJECT = Path(__file__).resolve().parents[1] / "pyproject.toml"


def test_version_is_0_13_0() -> None:
    assert spec_agents.__version__ == "0.13.0"


def test_pyproject_version_equals_dunder_version() -> None:
    project = tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))["project"]
    assert project["version"] == spec_agents.__version__


@pytest.mark.parametrize("name", ["budget", "usage", "secrets"])
def test_release_modules_import(name: str) -> None:
    assert importlib.import_module(f"spec_agents.{name}")
