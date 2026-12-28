"""Curated reference-doc lenses (domain-agnostic).

A "lens" is a named, focused extract from one or more reference docs. Each
lens specifies a list of (doc_filename, section_header) pairs. The loader
extracts each section from the start of its header line to the next header
at the same or higher level (e.g., asking for `## 1.2` extracts everything
up to the next `## ...` or `# ...`, including any `### 1.2.x` subsections).
Lines inside a fenced code block are never headers.

Header-anchored extraction is preferable to char-range because:
  - Stable across doc edits (as long as headers don't change)
  - Self-documenting (the lens declares which sections it cares about)
  - Cache-friendly (same lens content → same cache key under prompt caching)

Lens design principles:
  - Each lens is ~3000-6000 chars (~750-1500 tokens)
  - Lenses are composed by agents based on the data they're reasoning about
  - When unsure, prefer specificity over breadth — narrow lenses load faster
    and reduce noise in the agent's reasoning context

USAGE:
    from spec_agents.knowledge import LensLoader, Lens, LensSection

    LENSES = {
        "my_lens": Lens(
            name="my_lens",
            description="...",
            sections=(
                LensSection("doc.md", "## Some Section"),
                ...
            ),
        ),
    }

    loader = LensLoader(docs_root=Path("./docs"), lenses=LENSES)
    text = loader.load_lens("my_lens")
    combined = loader.load_lenses(["my_lens", "other_lens"])
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

import structlog

log = structlog.get_logger()


@dataclass(frozen=True)
class LensSection:
    """A single section to extract from a reference doc."""

    doc: str
    header: str  # exact match including leading #s, e.g. "## 1.2 Funding Rate and Basis Strategies"


@dataclass(frozen=True)
class Lens:
    """A named, focused extract from one or more reference docs."""

    name: str
    description: str
    sections: tuple[LensSection, ...]


@dataclass(frozen=True)
class ValidationIssue:
    """A section declared by a Lens that won't resolve at load time.

    Surfaced by :meth:`LensLoader.validate` and (warning-mode) by
    :meth:`LensLoader.__init__`. ``kind`` is one of:

    - ``"doc_missing"``  — the named doc file does not exist under ``docs_root``.
    - ``"header_missing"`` — the doc exists but no line matches the header.
    - ``"doc_unreadable"`` — the doc exists but is not UTF-8 text.
    """

    lens_name: str
    doc: str
    header: str
    kind: str


# ── Section-extraction helpers ────────────────────────────────────────────────


def _header_level(line: str) -> int:
    """Return the markdown header level (number of leading #s), or 0 if not a header."""
    stripped = line.lstrip()
    if not stripped.startswith("#"):
        return 0
    n = 0
    for ch in stripped:
        if ch == "#":
            n += 1
        else:
            break
    # Must be followed by space or end-of-line to count as a header
    if n < len(stripped) and stripped[n] not in (" ", "\t"):
        return 0
    return n


# An opening fence, possibly on a list item's own line ("- ```sh"). A backtick
# fence has no backtick after the marker; with one, the line is inline code.
_FENCE_OPEN = re.compile(r"\s*(?:(?:[-*+]|\d+[.)])\s+)*(`{3,}(?!.*`)|~{3,})")


def _fenced(lines: list[str]) -> list[bool]:
    """Say for each line whether it belongs to a ``` or ~~~ code block.

    As in CommonMark, a block ends at a line holding only the opening marker's
    character, at least as many times, and an unclosed block runs to the end.
    """
    flags: list[bool] = []
    marker = ""
    for line in lines:
        if marker:
            flags.append(True)
            stripped = line.strip()
            if len(stripped) >= len(marker) and set(stripped) == {marker[0]}:
                marker = ""
        else:
            match = _FENCE_OPEN.match(line)
            marker = match[1] if match else ""
            flags.append(bool(marker))
    return flags


def _find_header(lines: list[str], fenced: list[bool], header: str) -> int | None:
    """Return the index of the first line outside a fence that matches `header`, or None."""
    target = header.strip()
    for i, line in enumerate(lines):
        if not fenced[i] and line.strip() == target:
            return i
    return None


def _read_doc(doc_path: Path) -> str:
    """Read a UTF-8 doc, without the byte-order mark some editors put first."""
    return doc_path.read_text(encoding="utf-8-sig")


def _extract_section(doc_path: Path, header: str) -> str:
    """Extract a section starting at the matching header until the next same-or-higher header."""
    if not doc_path.exists():
        log.warning("knowledge.doc_missing", path=str(doc_path))
        return ""

    try:
        text = _read_doc(doc_path)
    except UnicodeDecodeError as exc:
        log.warning("knowledge.doc_unreadable", path=str(doc_path), error=str(exc))
        return ""
    lines = text.splitlines()
    fenced = _fenced(lines)

    start_idx = _find_header(lines, fenced, header)
    if start_idx is None:
        log.warning(
            "knowledge.section_not_found",
            doc=doc_path.name,
            header=header,
        )
        return ""

    target_level = _header_level(header.strip())
    end_idx = len(lines)
    for j in range(start_idx + 1, len(lines)):
        if fenced[j]:
            continue
        line_level = _header_level(lines[j])
        if 0 < line_level <= target_level:
            end_idx = j
            break

    return "\n".join(lines[start_idx:end_idx]).rstrip()


def _section_present(doc_path: Path, header: str) -> bool:
    """Return True if a line outside a code fence matches `header` exactly (after strip).

    Lightweight check used by :meth:`LensLoader.validate`. Does not log;
    the caller decides how to surface absence. Returns False on any I/O
    failure (caller treats that path as "header_missing" only after the
    separate doc-existence check has passed). Raises UnicodeDecodeError when
    the doc is not UTF-8.
    """
    try:
        text = _read_doc(doc_path)
    except OSError:
        return False
    lines = text.splitlines()
    return _find_header(lines, _fenced(lines), header) is not None


# ── LensLoader ────────────────────────────────────────────────────────────────


class LensLoader:
    """Loads lenses from a docs root + lens definition dict.

    Caching: per-(loader-instance, lens-name) via lru_cache on a bound method.
    Two different LensLoader instances (different docs_root) cache independently.
    """

    def __init__(self, docs_root: Path, lenses: dict[str, Lens]) -> None:
        self.docs_root = Path(docs_root)
        self.lenses = dict(lenses)
        # Per-instance cache so two loaders don't share cached text
        self._cache: dict[str, str] = {}
        # Eager validation: catches doc edits / missing files at construction
        # rather than at first load_lens() call. Warning-mode: never raises;
        # callers that want strict behavior can inspect validate() directly.
        for issue in self.validate():
            log.warning(
                "knowledge.lens_validation_issue",
                lens=issue.lens_name,
                doc=issue.doc,
                header=issue.header,
                kind=issue.kind,
            )

    def validate(self) -> list[ValidationIssue]:
        """Return a list of sections that won't resolve under current state.

        Iterates every ``(lens_name, section)`` pair in declaration order
        and checks: (a) the doc file exists under ``docs_root``, (b) it is
        UTF-8 text, and (c) a line in that doc matches the section's header
        exactly. Returns an
        empty list when every section resolves. Does not mutate loader
        state; safe to call from tests or operator scripts.
        """
        issues: list[ValidationIssue] = []
        for lens_name, lens in self.lenses.items():
            for section in lens.sections:
                doc_path = self.docs_root / section.doc
                if not doc_path.exists():
                    issues.append(
                        ValidationIssue(
                            lens_name=lens_name,
                            doc=section.doc,
                            header=section.header,
                            kind="doc_missing",
                        )
                    )
                    continue
                try:
                    kind = "" if _section_present(doc_path, section.header) else "header_missing"
                except UnicodeDecodeError:
                    kind = "doc_unreadable"
                if kind:
                    issues.append(
                        ValidationIssue(
                            lens_name=lens_name,
                            doc=section.doc,
                            header=section.header,
                            kind=kind,
                        )
                    )
        return issues

    def list_lenses(self) -> list[str]:
        """Return all available lens names sorted."""
        return sorted(self.lenses)

    def load_lens(self, name: str) -> str:
        """Load a single lens as a markdown text block ready for prompt injection."""
        if name in self._cache:
            return self._cache[name]
        if name not in self.lenses:
            raise KeyError(f"Unknown lens: {name!r}. Available: {sorted(self.lenses)}")
        lens = self.lenses[name]
        parts: list[str] = [
            f"# Lens: {lens.name}",
            f"_{lens.description}_",
            "",
        ]
        for sec in lens.sections:
            section_text = _extract_section(self.docs_root / sec.doc, sec.header)
            if not section_text:
                continue
            parts.append(f"## Source: {sec.doc}")
            parts.append("")
            parts.append(section_text)
            parts.append("")
        text = "\n".join(parts).rstrip()
        self._cache[name] = text
        return text

    def load_lenses(self, names: list[str]) -> str:
        """Load multiple lenses joined with horizontal rules."""
        if not names:
            return ""
        blocks = [self.load_lens(n) for n in names if n in self.lenses]
        return "\n\n---\n\n".join(b for b in blocks if b)
