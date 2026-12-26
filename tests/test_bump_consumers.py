"""scripts/bump_consumers.py moves every live app's spec-agents pin to the commit of a tag.

Works on temporary git repos only: CONSUMERS and the repo the tag is resolved in are patched,
so no real app folder is read or written.
"""

import importlib.util
import subprocess
import sys
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[1]
_SPEC = importlib.util.spec_from_file_location(
    "bump_consumers", _REPO / "scripts" / "bump_consumers.py"
)
assert _SPEC is not None and _SPEC.loader is not None
bump_consumers = importlib.util.module_from_spec(_SPEC)
sys.modules["bump_consumers"] = bump_consumers
_SPEC.loader.exec_module(bump_consumers)

TAG = "v9.8.7"
OLD_SHA = "a1" * 20
PIN_TEST = "tests/test_ship_spec_agents_pin.py"
OLD_PINS = [
    f"{owner}/spec_agents@{ref}"
    for owner in ("picnc6uy", "Glenn-s-Stack")
    for ref in ("v0.12.0", OLD_SHA)
]


def _git(repo: Path, *args: str) -> bytes:
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True).stdout


def _init(repo: Path) -> None:
    repo.mkdir(parents=True)
    _git(repo, "init", "-q")
    _git(repo, "config", "user.name", "Test")
    _git(repo, "config", "user.email", "test@example.invalid")


def _commit_all(repo: Path) -> None:
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "start")


def _pyproject(pin: str, tag: str) -> bytes:
    """CRLF, with comments that quote old pins and must stay as they are."""
    return (
        (
            "[project]\n"
            'name = "caf\u00e9"\n'
            "dependencies = [\n"
            f"    # pinned by the commit of {tag}, never by tag \u2013 see the notes\n"
            '    # was "spec-agents @ git+https://github.com/picnc6uy/spec_agents@v0.6.0"\n'
            '    # form: "spec-agents @ git+https://..."\n'
            f'    "spec-agents @ git+https://github.com/{pin}",\n'
            '    "other @ git+https://github.com/picnc6uy/other@v0.12.0",\n'
            "]\n"
        )
        .replace("\n", "\r\n")
        .encode()
    )


def _pin_test(pin: str, tag: str) -> bytes:
    """LF, no newline at the end."""
    return (
        f'"""The pin is the commit of {tag}. \u2713"""\n\n'
        f'PIN = "spec-agents @ git+https://github.com/{pin}"\n'
        'OLD = "github.com/picnc6uy/spec_agents@"'
    ).encode()


def _files(repo: Path) -> dict[str, bytes]:
    return {
        name: (repo / name).read_bytes()
        for name in ("pyproject.toml", PIN_TEST)
        if (repo / name).exists()
    }


def _app(repo: Path, pin: str = OLD_PINS[3], *, pin_test: bool = True) -> Path:
    _init(repo)
    (repo / "pyproject.toml").write_bytes(_pyproject(pin, "v0.12.0"))
    (repo / "notes.txt").write_bytes(b"notes\n")
    if pin_test:
        (repo / "tests").mkdir()
        (repo / PIN_TEST).write_bytes(_pin_test(pin, "v0.12.0"))
    _commit_all(repo)
    return repo


@pytest.fixture
def root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    for name in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "no-gitconfig"))
    monkeypatch.setattr(bump_consumers, "CONSUMERS", ())
    return tmp_path / "caf\u00e9 \u6f22"


@pytest.fixture
def sha(root: Path, monkeypatch: pytest.MonkeyPatch) -> str:
    """The commit an annotated TAG points at; the tag object and HEAD are other hashes."""
    kernel = root / "kernel"
    _init(kernel)
    (kernel / "a.txt").write_bytes(b"a\n")
    _commit_all(kernel)
    commit = _git(kernel, "rev-parse", "HEAD").decode().strip()
    _git(kernel, "tag", "-a", TAG, "-m", "release")
    _git(kernel, "commit", "-q", "--allow-empty", "-m", "later")
    _git(kernel, "branch", "v1.1.1")  # a branch, not a tag
    monkeypatch.setattr(bump_consumers, "KERNEL", kernel)
    return commit


def _run(monkeypatch: pytest.MonkeyPatch, apps: list[Path], *args: str) -> int:
    monkeypatch.setattr(bump_consumers, "CONSUMERS", tuple(apps))
    monkeypatch.setattr(sys, "argv", ["bump_consumers.py", *(args or (TAG,))])
    return bump_consumers.main()


def _right(sha: str) -> dict[str, bytes]:
    pin = f"Glenn-s-Stack/spec_agents@{sha}"
    return {"pyproject.toml": _pyproject(pin, TAG), PIN_TEST: _pin_test(pin, TAG)}


def _head(repo: Path) -> bytes:
    return _git(repo, "rev-parse", "HEAD")


def test_consumers_are_the_three_live_apps() -> None:
    home = r"C:\Users\ghendrick"
    assert sorted(str(p) for p in bump_consumers.CONSUMERS) == [
        rf"{home}\arbiter",
        rf"{home}\permit-lead-engine",
        rf"{home}\personal_os",
    ]
    assert _REPO == bump_consumers.KERNEL


@pytest.mark.parametrize("pin", OLD_PINS)
def test_every_pin_form_moves_in_both_files_and_one_commit(
    pin: str, root: Path, sha: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = _app(root / "app", pin)
    before = _head(app)
    assert _run(monkeypatch, [app]) == 0
    assert _files(app) == _right(sha)
    assert _git(app, "rev-parse", "HEAD~1") == before
    changed = _git(app, "diff", "--name-only", "HEAD~1", "HEAD").decode().split()
    assert changed == ["pyproject.toml", PIN_TEST]
    assert _git(app, "status", "--porcelain") == b""


def test_app_without_the_pin_test(root: Path, sha: str, monkeypatch: pytest.MonkeyPatch) -> None:
    app = _app(root / "app", pin_test=False)
    assert _run(monkeypatch, [app]) == 0
    assert _files(app) == {"pyproject.toml": _right(sha)["pyproject.toml"]}
    assert _git(app, "status", "--porcelain") == b""


def test_one_stale_file_is_enough_to_bump(
    root: Path, sha: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = _app(root / "app")
    # Dirty, but one of the two files the script owns, and first in git status.
    (app / "pyproject.toml").write_bytes(_right(sha)["pyproject.toml"])
    assert _run(monkeypatch, [app]) == 0
    assert _files(app) == _right(sha)
    assert _git(app, "status", "--porcelain") == b""


def test_two_pins_on_one_line_both_move(tmp_path: Path) -> None:
    pre = "spec-agents{} @ git+https://github.com/Glenn-s-Stack/spec_agents@{}"
    old, new = "a1" * 20, "b2" * 20
    line = 'dependencies = ["{}", "{}"]\n'
    f = tmp_path / "pyproject.toml"
    f.write_bytes(line.format(pre.format("", old), pre.format("[tui]", old)).encode())
    first = bump_consumers.bump_one(tmp_path, "v9.8.7", new, commit=False).status
    second = bump_consumers.bump_one(tmp_path, "v9.8.7", new, commit=False).status
    text = f.read_text(encoding="utf-8")
    assert old not in text, (first, second, text)
    assert (first, second) == ("bumped", "unchanged")


def test_pins_after_a_quoted_hash_move_and_a_trailing_comment_stays() -> None:
    new = "b2" * 20
    line = 'd = ["git+https://github.com/{}#egg=a", \'github.com/{}\']  # was "github.com/{}"\r\n'
    data = line.format(OLD_PINS[0], OLD_PINS[3], OLD_PINS[1]).encode()
    right = f"Glenn-s-Stack/spec_agents@{new}"
    assert bump_consumers.repin(data, TAG, new) == (
        line.format(right, right, OLD_PINS[1]).encode(),
        "v0.12.0",
    )


def test_already_right_is_unchanged(
    root: Path, sha: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    app = _app(root / "app")
    assert _run(monkeypatch, [app]) == 0
    head = _head(app)

    def no_write(*_: object) -> int:
        raise AssertionError("wrote a file that was already right")

    monkeypatch.setattr(Path, "write_bytes", no_write)
    assert bump_consumers.bump_one(app, TAG, sha, commit=True).status == "unchanged"
    capsys.readouterr()
    assert _run(monkeypatch, [app]) == 0
    assert "already at" in capsys.readouterr().out
    assert _head(app) == head


@pytest.mark.parametrize("tag", ["v0.0.1", "v1.1.1", "main"])
def test_unknown_tag_writes_nothing(
    tag: str, root: Path, sha: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = _app(root / "app")
    files, head = _files(app), _head(app)
    assert _run(monkeypatch, [app], tag) != 0
    assert _run(monkeypatch, [app], tag, "--no-commit") != 0
    assert (_files(app), _head(app)) == (files, head)


@pytest.mark.parametrize("name", ["pyproject.toml", PIN_TEST])
def test_no_pin_found_is_an_error(
    name: str, root: Path, sha: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, good = _app(root / "app"), _app(root / "good")
    (app / name).write_bytes(b"# github.com/picnc6uy/spec_agents@v0.6.0 is only a comment\n")
    _commit_all(app)
    files = _files(app)
    assert _run(monkeypatch, [app, good]) != 0
    assert _files(app) == files
    assert _files(good) == _right(sha)


def test_missing_app_is_an_error(root: Path, sha: str, monkeypatch: pytest.MonkeyPatch) -> None:
    assert _run(monkeypatch, [root / "gone"]) != 0


@pytest.mark.parametrize("other", ["notes.txt", "new \u00e9.txt"])
def test_other_changes_skip_the_app(
    other: str, root: Path, sha: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = _app(root / "app")
    (app / other).write_bytes(b"work in progress\n")
    files, head = _files(app), _head(app)
    assert _run(monkeypatch, [app]) == 1
    assert (_files(app), _head(app)) == (files, head)


def test_no_commit_writes_but_does_not_commit(
    root: Path, sha: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = _app(root / "app")
    head = _head(app)
    assert _run(monkeypatch, [app], TAG, "--no-commit") == 0
    assert _files(app) == _right(sha)
    assert _head(app) == head
    assert _git(app, "diff", "--cached", "--name-only") == b""
