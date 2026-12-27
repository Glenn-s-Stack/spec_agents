"""ship-ready standard S6 (planning decisions/2026-12-23-ship-ready-standard.md): Dependabot
proposes newer versions of the pinned CI actions, once a month in one pull request, for this
repo and for every repo made by scripts/new_repo.py."""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import new_repo  # noqa: E402

# The whole file, comments and blank lines aside: a second ecosystem, a registry or a token
# would be an extra line. No YAML library is a dependency here, so the text is compared.
EXPECTED = """\
version: 2
updates:
  - package-ecosystem: github-actions
    directory: "/"
    schedule:
      interval: monthly
    groups:
      actions:
        patterns:
          - "*"
""".splitlines()


def _settings(path: Path) -> list[str]:
    lines = path.read_text(encoding="utf-8").splitlines()
    return [line for line in lines if line.strip() and not line.lstrip().startswith("#")]


def test_own_dependabot_file_covers_actions_only_monthly_in_one_group() -> None:
    assert _settings(ROOT / ".github" / "dependabot.yml") == EXPECTED


def test_a_rendered_repo_gets_the_same_dependabot_file(tmp_path: Path) -> None:
    # A stand-in for planning/agent-task, so this also runs where planning is not checked out.
    canon = tmp_path / "planung-é-Ж"
    (canon / "scripts").mkdir(parents=True)
    (canon / "agent-templates").mkdir()
    for name in new_repo.MIRRORED_SCRIPTS:
        (canon / "scripts" / name).write_bytes(b"")
    (canon / "agent-templates" / new_repo.READING_ORDER).write_text("order\n", encoding="utf-8")
    work = tmp_path / "démo-Ж"
    work.mkdir()

    new_repo._render(work, "tmpl-demo", "tmpl_demo", "v0.0.0", "0" * 40, canon)

    rendered = work / ".github" / "dependabot.yml"
    assert rendered.is_file()
    assert _settings(rendered) == EXPECTED
