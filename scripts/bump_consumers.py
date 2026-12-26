#!/usr/bin/env python3
"""Point every live app's spec-agents pin at the commit of a release tag.

Usage:
    py -3.12 scripts/bump_consumers.py v0.13.0
    py -3.12 scripts/bump_consumers.py v0.13.0 --no-commit

Hardcodes the consumer list (CONSUMERS). Add new apps there when they
join the canonical stack.

The tag is resolved to its commit in this repo first; a tag that does not
exist here stops the run before any app is touched.

Per-consumer flow, in pyproject.toml and, when the app has it,
tests/test_ship_spec_agents_pin.py:
    1. Find the pin: github.com/<owner>/spec_agents@<tag or 40-hex commit>,
       under the old owner (picnc6uy) or the new one (Glenn-s-Stack).
       Pins quoted in # comments are left alone.
    2. Replace it with github.com/Glenn-s-Stack/spec_agents@<commit>, and
       make the words "the commit of vX.Y.Z" name the new tag. Every other
       byte, line endings included, stays.
    3. If --no-commit not set and a file changed: `git add` + commit both.
    4. Skip cleanly if already right, or if the working tree has
       uncommitted changes to other files (safer than auto-stashing).

Exits non-zero when an app was skipped for uncommitted changes, or when one
of its files holds no pin this script can find (nothing is written there).

Does NOT update CURRENT_STATE.md / HANDOVER.md prose -- that's editorial.
Does NOT push. Does NOT tag. Run AFTER tagging + pushing the kernel:

    cd c:/Users/ghendrick/spec_agents
    # ... bump pyproject version, commit, tag, push, push tags ...
    py -3.12 scripts/bump_consumers.py v0.13.0
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

KERNEL = Path(__file__).resolve().parents[1]  # the repo the tag is resolved in

CONSUMERS = (
    Path(r"C:\Users\ghendrick\personal_os"),
    Path(r"C:\Users\ghendrick\arbiter"),
    Path(r"C:\Users\ghendrick\permit-lead-engine"),
)

PYPROJECT = "pyproject.toml"
PIN_TEST = "tests/test_ship_spec_agents_pin.py"

# Bytes, not text: the apps mix CRLF and LF files, and both must survive.
_TAG = rb"v\d+\.\d+\.\d+(?![\w-]|\.\w)"
PIN_RE = re.compile(
    rb"github\.com/(?:picnc6uy|Glenn-s-Stack)/spec_agents@(" + _TAG + rb"|[0-9a-f]{40}(?!\w))"
)
# Within one line; a # inside a quoted string starts no comment.
STRING_OR_COMMENT_RE = re.compile(rb""""(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|#""")
WORDS_RE = re.compile(rb"(the commit of )" + _TAG)
TAG_RE = re.compile(r"v\d+\.\d+\.\d+")


@dataclass
class BumpResult:
    repo: Path
    status: str  # "bumped" | "unchanged" | "no-pin" | "missing" | "dirty-skipped"
    old_version: str | None = None
    commit_sha: str | None = None
    no_pin_in: str | None = None


def _git(repo: Path, *args: str, capture: bool = False) -> str:
    """Run git; the captured output is returned raw (not stripped)."""
    res = subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        stdout=subprocess.PIPE if capture else None,
    )
    return res.stdout.decode("utf-8", "surrogateescape") if capture else ""


def resolve_tag(tag: str) -> str | None:
    """The commit `tag` points at in KERNEL, or None when there is no such tag."""
    res = subprocess.run(
        [
            "git",
            "-C",
            str(KERNEL),
            "rev-parse",
            "--verify",
            "--quiet",
            f"refs/tags/{tag}^{{commit}}",
        ],
        capture_output=True,
    )
    return res.stdout.decode("ascii").strip() if res.returncode == 0 else None


def repin(data: bytes, tag: str, sha: str) -> tuple[bytes, str | None]:
    """`data` with its pins moved to `sha`, and the first old ref (None: no pin found)."""
    new_pin = f"github.com/Glenn-s-Stack/spec_agents@{sha}".encode()
    old_ref: str | None = None
    lines: list[bytes] = []
    for line in data.splitlines(keepends=True):
        tokens = STRING_OR_COMMENT_RE.finditer(line)
        end = next((t.start() for t in tokens if t.group().startswith(b"#")), len(line))
        code, comment = line[:end], line[end:]
        if match := PIN_RE.search(code):
            old_ref = old_ref or match.group(1).decode()
            line = PIN_RE.sub(new_pin, code) + comment
        lines.append(WORDS_RE.sub(rb"\g<1>" + tag.encode(), line))
    return b"".join(lines), old_ref


def _dirty_paths(repo: Path) -> list[str]:
    # -z: no quoting of non-ASCII paths. A rename adds its old path as an entry of its own.
    out = _git(
        repo, "status", "--porcelain", "-z", "--no-renames", "--untracked-files=all", capture=True
    )
    return [entry[3:] for entry in out.split("\0") if entry]


def bump_one(repo: Path, new_tag: str, sha: str, *, commit: bool) -> BumpResult:
    if not (repo / PYPROJECT).exists():
        return BumpResult(repo, "missing")
    names = [name for name in (PYPROJECT, PIN_TEST) if (repo / name).exists()]
    changed: dict[str, bytes] = {}
    old_version: str | None = None
    for name in names:
        data = (repo / name).read_bytes()
        new_data, old_ref = repin(data, new_tag, sha)
        if old_ref is None:
            return BumpResult(repo, "no-pin", no_pin_in=name)
        old_version = old_version or old_ref
        if new_data != data:
            changed[name] = new_data
    if not changed:
        return BumpResult(repo, "unchanged", old_version=old_version)

    # Skip if anything OTHER than the two pin files is dirty. Safer than auto-stash.
    if commit and any(path not in names for path in _dirty_paths(repo)):
        return BumpResult(repo, "dirty-skipped", old_version=old_version)

    for name, new_data in changed.items():
        (repo / name).write_bytes(new_data)

    commit_sha: str | None = None
    if commit:
        _git(repo, "add", *names)
        _git(repo, "commit", "-m", f"chore: bump spec_agents pin to {new_tag}")
        commit_sha = _git(repo, "rev-parse", "--short", "HEAD", capture=True).strip()
    return BumpResult(repo, "bumped", old_version=old_version, commit_sha=commit_sha)


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("tag", help="Target version tag, e.g. v0.13.0")
    parser.add_argument(
        "--no-commit",
        action="store_true",
        help="Update files but don't git-commit (review diffs, commit manually).",
    )
    args = parser.parse_args()

    if not TAG_RE.fullmatch(args.tag):
        print(f"error: tag must look like vX.Y.Z, got: {args.tag}", file=sys.stderr)
        return 2
    sha = resolve_tag(args.tag)
    if sha is None:
        print(f"error: no tag {args.tag} in this repo; nothing changed", file=sys.stderr)
        return 2

    results = [bump_one(repo, args.tag, sha, commit=not args.no_commit) for repo in CONSUMERS]

    print(f"\nBumping spec_agents pin -> {args.tag} ({sha}) across {len(results)} consumers:\n")
    for r in results:
        name = r.repo.name
        if r.status == "bumped":
            tail = f" -> {r.commit_sha}" if r.commit_sha else " (uncommitted)"
            print(f"  [bumped]   {name}: {r.old_version} -> {args.tag}{tail}")
        elif r.status == "unchanged":
            print(f"  [skip]     {name}: already at {args.tag}")
        elif r.status == "no-pin":
            print(f"  [error]    {name}: no spec-agents pin found in {r.no_pin_in}")
        elif r.status == "missing":
            print(f"  [error]    {name}: no pyproject.toml")
        elif r.status == "dirty-skipped":
            print(f"  [skip]     {name}: working tree dirty; resolve and re-run")

    if any(r.status in ("dirty-skipped", "no-pin", "missing") for r in results):
        return 1
    if any(r.status == "bumped" for r in results) and not args.no_commit:
        print(
            "\nReminder: update CURRENT_STATE.md / HANDOVER.md prose if it "
            "mentions the kernel version."
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
