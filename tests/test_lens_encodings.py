"""A lens doc saved with a UTF-8 BOM loads whole; one that is not UTF-8 is an issue, not a crash."""

import codecs
from pathlib import Path

import pytest
from structlog.testing import capture_logs

from spec_agents.knowledge.lenses import Lens, LensLoader, LensSection, ValidationIssue

_TEXT = "# Top\n\nCaf\u00e9 body.\n\n## Next\n\nNext body.\n"


@pytest.fixture
def docs_root(tmp_path: Path) -> Path:
    root = tmp_path / "docs_\u00e9_\u65e5\u672c"
    root.mkdir()
    return root


def _lenses(*sections: LensSection) -> dict[str, Lens]:
    return {"lens": Lens(name="lens", description="d", sections=sections)}


@pytest.mark.parametrize("bom", [b"", codecs.BOM_UTF8], ids=["plain", "bom"])
def test_utf8_doc_loads_its_first_header(docs_root: Path, bom: bytes) -> None:
    (docs_root / "doc.md").write_bytes(bom + _TEXT.encode("utf-8"))
    loader = LensLoader(docs_root, _lenses(LensSection("doc.md", "# Top")))
    assert loader.validate() == []
    assert loader.load_lens("lens") == f"# Lens: lens\n_d_\n\n## Source: doc.md\n\n{_TEXT}".rstrip()


@pytest.mark.parametrize("encoding", ["cp1252", "utf-16"])
def test_doc_that_is_not_utf8_is_an_issue_and_is_skipped(docs_root: Path, encoding: str) -> None:
    (docs_root / "bad.md").write_bytes(_TEXT.encode(encoding))
    (docs_root / "good.md").write_bytes(_TEXT.encode("utf-8"))
    lenses = _lenses(LensSection("bad.md", "# Top"), LensSection("good.md", "## Next"))

    with capture_logs() as init_logs:
        loader = LensLoader(docs_root, lenses)
    assert [(e["event"], e["log_level"], e["doc"], e["kind"]) for e in init_logs] == [
        ("knowledge.lens_validation_issue", "warning", "bad.md", "doc_unreadable")
    ]
    assert loader.validate() == [
        ValidationIssue(lens_name="lens", doc="bad.md", header="# Top", kind="doc_unreadable")
    ]

    with capture_logs() as load_logs:
        text = loader.load_lens("lens")
    assert text == "# Lens: lens\n_d_\n\n## Source: good.md\n\n## Next\n\nNext body."
    assert [(e["event"], e["log_level"]) for e in load_logs] == [
        ("knowledge.doc_unreadable", "warning")
    ]
    assert "bad.md" in load_logs[0]["path"]
