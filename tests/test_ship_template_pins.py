"""ship-ready standard S5 and S6 (planning decisions/2026-12-23-ship-ready-standard.md): a repo made
by scripts/new_repo.py pins spec-agents by commit under Glenn-s-Stack, and its CI and spec_agents'
own CI pin actions by commit with a read-only token."""

from __future__ import annotations

import re
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import new_repo  # noqa: E402

TEMPLATE = ROOT / "templates" / "new_repo"
CANON = Path.home() / "planning" / "agent-task"
V0_12_0 = "0583df23b8b7f6378e76a5be53f2fecbef7196ad"  # pragma: allowlist secret
USES = re.compile(r"^\s*(?:-\s*)?uses:\s*(?P<ref>\S+)(?P<rest>.*)$", re.MULTILINE)


def _assert_hardened(text: str, where: str) -> None:
    refs = list(USES.finditer(text))
    assert len(refs) >= 2, where
    for m in refs:
        assert re.fullmatch(r"[\w.-]+/[\w./-]+@[0-9a-f]{40}", m.group("ref")), (
            where,
            m.group("ref"),
        )
        assert re.search(r"#\s*v\d+\.\d+\.\d+", m.group("rest")), (where, m.group("ref"))
    assert re.search(r"^permissions:\s*\n\s+contents:\s*read\s*$", text, re.MULTILINE), where
    assert not re.search(r":\s*write\b", text), where


def test_no_template_names_the_old_owner() -> None:
    for path in TEMPLATE.rglob("*.tmpl"):
        assert "picnc6uy" not in path.read_text(encoding="utf-8"), path


def _git(*args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(ROOT), *args], capture_output=True, text=True, check=False
    ).stdout.strip()


def test_tag_commit_resolves_a_ref_to_its_full_commit() -> None:
    # CI checks out one commit and no tags, so the ref that is always there is HEAD.
    assert new_repo.tag_commit("HEAD") == _git("rev-parse", "HEAD")
    with pytest.raises(new_repo.GenerateError):
        new_repo.tag_commit("v0.0.0-no-such-tag")


@pytest.mark.skipif(not _git("tag", "-l", "v0.12.0"), reason="tags not fetched (CI checkout)")
def test_tag_commit_peels_an_annotated_tag_to_its_commit() -> None:
    assert new_repo.tag_commit("v0.12.0") == V0_12_0


def test_ci_template_and_own_ci_pin_actions_by_commit_and_read_only() -> None:
    _assert_hardened(
        (TEMPLATE / ".github" / "workflows" / "ci.yml.tmpl").read_text(encoding="utf-8"),
        "ci.yml.tmpl",
    )
    _assert_hardened(
        (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8"), "ci.yml"
    )


@pytest.mark.skipif(not (CANON / "scripts").is_dir(), reason="planning/agent-task not found")
def test_a_rendered_repo_pins_the_commit_under_the_canonical_owner(tmp_path: Path) -> None:
    sha = new_repo.tag_commit("HEAD")
    new_repo._render(tmp_path, "tmpl-demo", "tmpl_demo", "v0.12.0", sha, CANON)
    project = tomllib.loads((tmp_path / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    assert project["dependencies"] == [
        f"spec-agents @ git+https://github.com/Glenn-s-Stack/spec_agents@{sha}"
    ]
    _assert_hardened(
        (tmp_path / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8"), "rendered"
    )
