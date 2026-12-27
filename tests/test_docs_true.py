"""README.md and docs/CONVENTIONS.md say only what the code does (card sa-docs-true)."""

from __future__ import annotations

import importlib
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = ROOT / "src" / "spec_agents"
DOCS = ("README.md", "docs/CONVENTIONS.md")
DOTTED = re.compile(r"\bspec_agents(?:\.[A-Za-z_]\w*)+")


def _text(name: str) -> str:
    return (ROOT / name).read_text(encoding="utf-8")


def _flat(text: str) -> str:
    """Lower case, markdown marks dropped, line wraps folded: a phrase matches wherever it wraps."""
    return " ".join(re.sub(r"[*`]", "", text).lower().split())


def _public_parts() -> set[str]:
    return {
        p.stem
        for p in PACKAGE.iterdir()
        if not p.name.startswith("_")
        and (p.suffix == ".py" or (p.is_dir() and any(p.glob("*.py"))))
    }


def _resolves(dotted: str) -> bool:
    obj: object = importlib.import_module("spec_agents")
    path = "spec_agents"
    for part in dotted.split(".")[1:]:
        path = f"{path}.{part}"
        try:
            obj = importlib.import_module(path)
        except ModuleNotFoundError as exc:
            # Only "this path is not a module" falls through; a broken import inside one is real.
            if exc.name is None or not (path == exc.name or path.startswith(f"{exc.name}.")):
                raise
            if not hasattr(obj, part):
                return False
            obj = getattr(obj, part)
    return True


@pytest.mark.parametrize("doc", DOCS)
def test_every_dotted_name_exists(doc: str) -> None:
    names = set(DOTTED.findall(_text(doc)))
    assert names, f"{doc} names no spec_agents part"
    assert [n for n in sorted(names) if not _resolves(n)] == []


def test_readme_names_every_public_part() -> None:
    parts = _public_parts()
    assert parts
    named = {n.split(".")[1] for n in DOTTED.findall(_text("README.md"))}
    assert sorted(parts - named) == []


def test_readme_shows_the_new_app_command_and_no_memory_layer() -> None:
    text = _text("README.md")
    assert "py -3.12 scripts/new_repo.py NAME --dest DIR" in text
    assert not re.search(r"\bmemory\b", text, re.IGNORECASE)


def test_secrets_section_says_keyring() -> None:
    match = re.search(r"^## Secrets\n(.*?)(?=^## |\Z)", _text("docs/CONVENTIONS.md"), re.M | re.S)
    assert match
    section = _flat(match.group(1))
    assert "keyring" in section
    assert "get_secret" in section
    assert not re.search(
        r"\b(?:live|lives|stored|kept|go|belong) in (?:an? |the )?\.env\b", section
    )


@pytest.mark.parametrize("doc", DOCS)
def test_pyright_is_not_called_strict(doc: str) -> None:
    text = _flat(_text(doc))
    assert not re.search(r"\bpyright\W+(?:\w+\W+){0,6}strict\b", text)
    assert not re.search(r"\bstrict\W+(?:\w+\W+){0,6}pyright\b", text)


@pytest.mark.parametrize(
    "gone", ["spectacular", "photo_archive", "dictionary", "verification template"]
)
def test_conventions_does_not_describe_retired_things(gone: str) -> None:
    assert gone not in _flat(_text("docs/CONVENTIONS.md"))
