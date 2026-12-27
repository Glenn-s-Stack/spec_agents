"""ship-ready standard S2 (planning decisions/2026-12-23-ship-ready-standard.md): a repo made by
scripts/new_repo.py has one paths.py that puts config, data, cache and logs in the user folder,
apart from the program. Every case points at tmp_path; the real user folders are never touched."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import new_repo  # noqa: E402

CANON = Path.home() / "planning" / "agent-task"
KINDS = ("config", "data", "cache", "logs")

pytestmark = pytest.mark.skipif(
    not (CANON / "scripts").is_dir(), reason="planning/agent-task not found"
)


def _load(path: Path) -> ModuleType:
    spec = importlib.util.spec_from_file_location("tmpl_demo_paths", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def source(tmp_path_factory: pytest.TempPathFactory) -> Path:
    work = tmp_path_factory.mktemp("rendered")
    new_repo._render(work, "tmpl-demo", "tmpl_demo", "v0.12.0", "0" * 40, CANON)
    return work / "src" / "tmpl_demo" / "paths.py"


@pytest.fixture
def paths(source: Path) -> ModuleType:
    return _load(source)


@pytest.fixture
def box(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A non-ASCII folder holding a fake Windows user: home, LOCALAPPDATA and the program."""
    box = tmp_path / "Zoë 日本"
    for name in ("home", "local", "app"):
        (box / name).mkdir(parents=True)
    for var in ("CONFIG", "DATA", "CACHE", "STATE"):
        monkeypatch.delenv(f"XDG_{var}_HOME", raising=False)
    monkeypatch.delenv("TMPL_DEMO_HOME", raising=False)
    monkeypatch.setenv("LOCALAPPDATA", str(box / "local"))
    monkeypatch.setattr(Path, "home", lambda: box / "home")
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.delattr(sys, "frozen", raising=False)
    monkeypatch.setattr(sys, "executable", str(box / "app" / "tmpl-demo.exe"))
    return box


def _four(paths: ModuleType) -> list[Path]:
    return [paths.config_dir(), paths.data_dir(), paths.cache_dir(), paths.log_dir()]


def _under(root: Path) -> list[Path]:
    return [root / kind for kind in KINDS]


def _write_config(box: Path, text: str, encoding: str = "utf-8") -> Path:
    config = box / "local" / "tmpl-demo" / "config" / "config.toml"
    config.parent.mkdir(parents=True)
    config.write_text(text, encoding=encoding)
    return config


def test_env_var_wins_over_portable_and_config(
    paths: ModuleType, box: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    (box / "app" / "portable.txt").touch()
    _write_config(box, f"data_dir = '{box / 'moved'}'")
    monkeypatch.setenv("TMPL_DEMO_HOME", str(box / "x"))
    assert _four(paths) == _under(box / "x")


def test_frozen_with_portable_txt_uses_userdata_and_ignores_config(
    paths: ModuleType, box: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    (box / "app" / "portable.txt").touch()
    _write_config(box, f"data_dir = '{box / 'moved'}'")
    assert _four(paths) == _under(box / "app" / "userdata")


def test_portable_txt_does_nothing_when_not_frozen(paths: ModuleType, box: Path) -> None:
    (box / "app" / "portable.txt").touch()
    assert _four(paths) == _under(box / "local" / "tmpl-demo")


@pytest.mark.parametrize("name", ["deck.json", "portable", "portable.txt.txt", "Portable.txt"])
def test_another_file_beside_the_program_does_nothing(
    paths: ModuleType, box: Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    (box / "app" / name).touch()
    assert _four(paths) == _under(box / "local" / "tmpl-demo")


def test_a_folder_named_portable_txt_does_nothing(
    paths: ModuleType, box: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    (box / "app" / "portable.txt").mkdir()
    assert _four(paths) == _under(box / "local" / "tmpl-demo")


# Notepad can save UTF-8 with a byte order mark.
@pytest.mark.parametrize("encoding", ["utf-8", "utf-8-sig"])
def test_config_toml_moves_data_only(paths: ModuleType, box: Path, encoding: str) -> None:
    _write_config(box, f"data_dir = '{box / 'moved'}'", encoding)
    config, _, cache, logs = _under(box / "local" / "tmpl-demo")
    assert _four(paths) == [config, box / "moved", cache, logs]


def test_config_toml_without_the_key_changes_nothing(paths: ModuleType, box: Path) -> None:
    _write_config(box, "theme = 'dark'")
    assert _four(paths) == _under(box / "local" / "tmpl-demo")


@pytest.mark.parametrize("text", ['data_dir = "D:\\data"', "data_dir = 3", "data_dir = ''"])
def test_a_bad_config_toml_is_an_error_that_names_the_file(
    paths: ModuleType, box: Path, text: str
) -> None:
    config = _write_config(box, text)
    with pytest.raises(ValueError) as err:
        paths.data_dir()
    assert str(config) in str(err.value)


def test_windows_defaults(paths: ModuleType, box: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert _four(paths) == _under(box / "local" / "tmpl-demo")
    monkeypatch.delenv("LOCALAPPDATA")
    assert _four(paths) == _under(box / "home" / "AppData" / "Local" / "tmpl-demo")


def test_macos_defaults(paths: ModuleType, box: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "platform", "darwin")
    root = box / "home" / "Library" / "Application Support" / "tmpl-demo"
    assert _four(paths) == _under(root)


def test_xdg_defaults(paths: ModuleType, box: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    home = box / "home"
    fallbacks = [
        home / ".config" / "tmpl-demo",
        home / ".local" / "share" / "tmpl-demo",
        home / ".cache" / "tmpl-demo",
        home / ".local" / "state" / "tmpl-demo",
    ]
    assert _four(paths) == fallbacks
    names = ("CONFIG", "DATA", "CACHE", "STATE")
    for var in names:  # the XDG standard says a relative value is ignored
        monkeypatch.setenv(f"XDG_{var}_HOME", "relative")
    assert _four(paths) == fallbacks
    for var in names:
        monkeypatch.setenv(f"XDG_{var}_HOME", str(box / var))
    assert _four(paths) == [box / var / "tmpl-demo" for var in names]


def test_calls_create_nothing(
    paths: ModuleType, box: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (box / "app" / "portable.txt").touch()
    before = sorted(box.rglob("*"))
    for platform in ("win32", "darwin", "linux"):
        monkeypatch.setattr(sys, "platform", platform)
        _four(paths)
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    _four(paths)
    monkeypatch.setenv("TMPL_DEMO_HOME", str(box / "x"))
    _four(paths)
    assert sorted(box.rglob("*")) == before


def test_results_do_not_depend_on_where_the_source_sits(source: Path, box: Path) -> None:
    text = source.read_text(encoding="utf-8")
    assert "__file__" not in text
    copy = box / "app" / "paths.py"
    copy.write_text(text, encoding="utf-8")
    assert _four(_load(copy)) == _four(_load(source)) == _under(box / "local" / "tmpl-demo")
