"""SessionStart check for Forge v2: the repo's Claude Code settings are sound.

Usage: py -3.12 kit/check_settings.py [repo folder]   (default: $CLAUDE_PROJECT_DIR or the current folder) Prints a hook JSON reply. Problems go to Glenn (systemMessage) and to Claude (additionalContext)."""

from __future__ import annotations

import json
import os
import re
import sys
from itertools import accumulate
from pathlib import Path

SETTINGS = (".claude/settings.json", ".claude/settings.local.json")
REQUIRED = ".claude/settings.json"
SECRET_VARS = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_EFFORT_LEVEL")
TOOL_RULE = re.compile(r"^[A-Za-z_][\w:-]*\(")


def rule_problem(rule) -> str | None:
    """A permission rule such as Bash(git status:*) must close every bracket it opens."""
    if not isinstance(rule, str):
        return f"rule {rule!r} is not a string"
    if not TOOL_RULE.match(rule):
        return None
    depths = list(accumulate({"(": 1, ")": -1}.get(ch, 0) for ch in rule))
    return f"rule {rule!r} has no matching closing ')'" if min(depths) < 0 or depths[-1] != 0 or not rule.endswith(")") else None


def file_problems(name: str, data) -> list[str]:
    if not isinstance(data, dict):
        return [f"{name}: top level is not an object"]
    out = []
    perms = data.get("permissions") or {}
    for kind in ("allow", "deny", "ask"):
        out += [f"{name} permissions.{kind}: {p}" for rule in perms.get(kind) or [] if (p := rule_problem(rule))]
    env = data.get("env") or {}
    for var in SECRET_VARS:
        if env.get(var):
            out.append(f"{name} env sets {var}; remove it (Max plan only, effort is pinned per agent)")
    for entry in (data.get("hooks") or {}).get("PreToolUse") or []:
        for hook in entry.get("hooks") or [] if isinstance(entry, dict) else []:
            if "guard.py" in str(hook.get("command")) and (hook.get("onFailure") != "block" or not hook.get("timeout")):
                out.append(f'{name} guard hook needs "onFailure": "block" and a "timeout" (without them a crashing guard lets the call run)')
    return out


def problems(repo: Path) -> list[str]:
    out = []
    for rel in SETTINGS:
        path = repo / rel
        if not path.exists():
            out += [f"{rel} is missing"] if rel == REQUIRED else []
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8-sig"))
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            out.append(f"{rel} does not parse: {exc}")
            continue
        out += file_problems(rel, data)
    return out


def main(argv: list[str]) -> int:
    repo = Path(argv[1] if len(argv) > 1 else os.environ.get("CLAUDE_PROJECT_DIR") or os.getcwd())
    found = problems(repo)
    if found:
        text = "Forge settings check found problems:\n" + "\n".join(f"- {p}" for p in found)
        reply = {"systemMessage": text, "hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": text}}
        sys.stdout.buffer.write(json.dumps(reply).encode("utf-8"))
    return 1 if found else 0


if __name__ == "__main__":
    main(sys.argv)
    sys.exit(0)  # SessionStart cannot block; the message is the signal
