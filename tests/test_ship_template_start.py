"""ship-ready standard S1 and S4 (planning decisions/2026-12-23-ship-ready-standard.md): a repo made
by scripts/new_repo.py has a start command named after it, and that command answers --version from
the one version in pyproject.toml. (tests/test_new_repo.py runs the new repo's own gates.)"""

from __future__ import annotations

import os
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import new_repo  # noqa: E402

CANON = Path.home() / "planning" / "agent-task"

pytestmark = pytest.mark.skipif(
    not (CANON / "scripts").is_dir(), reason="planning/agent-task not found"
)


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    work = tmp_path / "añb-Ω" / "tmpl-demo"  # a non-ASCII path on purpose
    work.mkdir(parents=True)
    new_repo._render(work, "tmpl-demo", "tmpl_demo", "v0.12.0", "0" * 40, CANON)
    return work


def _start(repo: Path, *args: str, extra: Path | None = None) -> subprocess.CompletedProcess[str]:
    paths = [str(repo / "src")] + ([str(extra)] if extra else [])
    env = os.environ | {"PYTHONPATH": os.pathsep.join(paths), "PYTHONUTF8": "1"}
    return subprocess.run(
        [sys.executable, "-m", "tmpl_demo", *args],
        cwd=repo,
        env=env,
        capture_output=True,
        encoding="utf-8",
        check=False,
    )


def test_the_start_command_is_named_after_the_app(repo: Path) -> None:
    project = tomllib.loads((repo / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    assert project["scripts"] == {"tmpl-demo": "tmpl_demo.cli:main"}


def test_version_comes_from_the_installed_metadata(repo: Path, tmp_path: Path) -> None:
    site = tmp_path / "site-é"
    info = site / "tmpl_demo-9.9.9.dist-info"
    info.mkdir(parents=True)
    (info / "METADATA").write_text(
        "Metadata-Version: 2.1\nName: tmpl-demo\nVersion: 9.9.9\n", encoding="utf-8"
    )
    done = _start(repo, "--version", extra=site)
    assert (done.returncode, done.stdout) == (0, "tmpl-demo 9.9.9\n"), done.stderr


def test_version_without_metadata_says_not_installed(repo: Path) -> None:
    done = _start(repo, "--version")
    assert (done.returncode, done.stdout) == (0, "tmpl-demo (not installed)\n"), done.stderr


def test_the_version_is_typed_once(repo: Path) -> None:
    holders = [
        f.relative_to(repo).as_posix()
        for f in repo.rglob("*")
        if f.is_file() and b"0.1.0" in f.read_bytes()
    ]
    assert holders == ["pyproject.toml"]


def test_no_argument_exits_zero(repo: Path) -> None:
    done = _start(repo)
    assert done.returncode == 0, done.stderr


def test_current_state_names_the_start_command(repo: Path) -> None:
    text = (repo / "docs" / "CURRENT_STATE.md").read_text(encoding="utf-8")
    assert "`tmpl-demo --version`" in text
    assert "One module" not in text
    assert "Nothing else exists yet" not in text
