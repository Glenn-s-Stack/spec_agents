"""sa-starter-test-runs-in-gate: new_repo.py and its end-to-end test find planning and forge-v2
from a worktree of spec_agents, whose parent folder holds neither checkout."""

from pathlib import Path

import pytest

from tests import test_new_repo
from tests.test_new_repo import new_repo


@pytest.fixture
def places(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    """(a worktree-like REPO_ROOT, a home folder), both used by new_repo, neither with checkouts."""
    root = tmp_path / "wörktrees" / "wf_1"
    home = tmp_path / "hömé"
    root.mkdir(parents=True)
    home.mkdir()
    monkeypatch.setattr(new_repo, "REPO_ROOT", root)
    monkeypatch.setattr(Path, "home", lambda: home)
    return root, home


def _make_planning(folder: Path) -> None:
    (folder / "agent-task" / "scripts").mkdir(parents=True)
    templates = folder / "agent-task" / "agent-templates"
    templates.mkdir()
    (templates / new_repo.READING_ORDER).write_text("order\n", encoding="utf-8")


def _missing(tmp_path: Path, **given: Path) -> str:
    """The refusal generate() gives for the first folder it cannot use."""
    with pytest.raises(new_repo.GenerateError) as exc:
        new_repo.generate("tmpl-demo", tmp_path / "dest", **given)
    return str(exc.value)


def test_find_sibling_prefers_the_folder_beside_the_repo(places: tuple[Path, Path]) -> None:
    root, home = places
    (root.parent / "planning").mkdir()
    (home / "planning").mkdir()
    assert new_repo.find_sibling("planning", root, home) == root.parent / "planning"


def test_find_sibling_falls_back_to_home(places: tuple[Path, Path]) -> None:
    root, home = places
    assert new_repo.find_sibling("planning", root, home) == home / "planning"


def test_generate_looks_in_home_from_a_worktree(tmp_path: Path, places: tuple[Path, Path]) -> None:
    _, home = places
    assert f"missing {home / 'planning'}" in _missing(tmp_path)
    _make_planning(home / "planning")
    assert f"missing {home / 'forge-v2'}" in _missing(tmp_path)


def test_generate_uses_a_given_path_as_given(tmp_path: Path, places: tuple[Path, Path]) -> None:
    root, home = places
    for folder in (root.parent, home):
        _make_planning(folder / "planning")
        (folder / "forge-v2").mkdir()
    given = tmp_path / "given"
    assert f"missing {given}" in _missing(tmp_path, planning=given)
    assert f"missing {given}" in _missing(tmp_path, forge=given)


@pytest.mark.parametrize(("attr", "name"), [("_PLANNING", "planning"), ("_FORGE", "forge-v2")])
def test_end_to_end_test_finds_the_checkouts_in_home(attr: str, name: str) -> None:
    found = getattr(test_new_repo, attr)
    assert found == new_repo.find_sibling(name, new_repo.REPO_ROOT, Path.home())
    assert found.is_dir() or not (Path.home() / name).is_dir()


def test_end_to_end_test_still_skips_without_checkouts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(test_new_repo.shutil, "which", lambda tool, path=None: tool)
    monkeypatch.setattr(test_new_repo, "_PLANNING", tmp_path / "planning")
    monkeypatch.setattr(test_new_repo, "_FORGE", tmp_path / "forge-v2")
    with pytest.raises(pytest.skip.Exception, match="checkouts not found"):
        test_new_repo.test_generated_repo_passes_its_own_gates_on_first_commit(tmp_path)
