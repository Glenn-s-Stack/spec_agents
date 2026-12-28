"""A line starting with # inside a fenced code block is never a header to a lens."""

from pathlib import Path

import pytest

from spec_agents.knowledge.lenses import Lens, LensLoader, LensSection

_INSTALL = """\
## Install
Run this:
```sh
# make the venv first
py -3.12 -m venv .venv
```
Then install QXTAIL."""


def _loader(tmp_path: Path, doc: str, header: str) -> LensLoader:
    docs = tmp_path / "docs é中"
    docs.mkdir()
    (docs / "fence.md").write_text(doc, encoding="utf-8")
    lens = Lens("fence", "fence test", (LensSection("fence.md", header),))
    return LensLoader(docs, {"fence": lens})


def _section(tmp_path: Path, doc: str, header: str) -> str:
    text = _loader(tmp_path, doc, header).load_lens("fence")
    _, found, section = text.partition("## Source: fence.md\n\n")
    assert found, text
    return section


def test_section_keeps_its_fence_and_stops_at_the_next_header(tmp_path: Path) -> None:
    doc = f"# Guide\n{_INSTALL}\n## Use\nUse it.\n"
    assert _section(tmp_path, doc, "## Install") == _INSTALL


@pytest.mark.parametrize(
    "block",
    [
        pytest.param("~~~\n# a\n```\n# b\n~~~", id="tilde-holds-backticks"),
        pytest.param("```\n# a\n~~~\n# b\n```", id="backtick-holds-tildes"),
        pytest.param("````md\n```sh\n# a\n```\n# b\n````", id="longer-fence-holds-shorter"),
        pytest.param("```\n# a\n```sh\n# b\n```", id="info-string-does-not-close"),
        pytest.param("```\n# a\n`````", id="longer-close"),
        pytest.param("1. Step:\n\n    ```sh\n    # a\n    ```", id="indented-in-a-list"),
        pytest.param("- ```sh\n  # a\n  ```", id="opened-on-a-list-marker"),
        pytest.param("```not a fence``` is inline code", id="inline-code"),
    ],
)
@pytest.mark.parametrize("end", ["# Next", "## Next"])
def test_fence_forms_close_where_they_should(tmp_path: Path, block: str, end: str) -> None:
    section = f"## S\n{block}\ntail"
    assert _section(tmp_path, f"# Top\n{section}\n{end}\nafter\n", "## S") == section


def test_start_is_the_real_header_not_the_one_in_a_fence(tmp_path: Path) -> None:
    doc = "# Top\n```md\n## S\nsample\n```\n## S\nreal\n## Next\n"
    assert _section(tmp_path, doc, "## S") == "## S\nreal"


def test_header_only_inside_a_fence_is_reported_missing(tmp_path: Path) -> None:
    loader = _loader(tmp_path, "# Top\n~~~md\n## S\nsample\n~~~\ntail\n", "## S")
    assert [issue.kind for issue in loader.validate()] == ["header_missing"]
    assert "sample" not in loader.load_lens("fence")


def test_section_without_a_fence_is_unchanged(tmp_path: Path) -> None:
    section = "## S\n\n  body  \n#not a header\n### Sub\n\tmore"
    assert _section(tmp_path, f"# Top\n{section}\n\n# Next\n", "## S") == section
