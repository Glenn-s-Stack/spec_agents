---
name: cards
description: Draft Forge cards from DONE.md lines or a backlog file and put them on the board (board.toml).
argument-hint: "[DONE.md line numbers, or a backlog file path]"
disable-model-invocation: true
allowed-tools: Read, Glob, Grep, Bash(py -3.12 .claude/kit/board.py *)
---

Draft cards for this sprint from: $ARGUMENTS (DONE.md line numbers, or a backlog file). Run from the repo root.

1. Read CLAUDE.md, DONE.md and the source lines. Read only enough code to name real files and tests.
2. Draft one card per small, testable step. Each card has:
   - slug: lower-case words and dashes, unique on the board;
   - goal: the DONE.md line it serves, word for word;
   - property: a number or a rule a test can check, such as "export rejects rows without an email";
   - done_when: one command that fails now and passes when the card is done, usually
     `py -3.12 -m pytest tests/test_x.py::test_y -q`;
   - risk_paths: the files or globs it will touch.
   A card the size of an afternoon is too big; split it. If a line can't be turned into a property, say so and
   don't draft it.
3. Show the drafts as a table (slug, property, done_when, risk_paths) and wait for Glenn's edits and OK.
4. Add each approved card:
   `py -3.12 .claude/kit/board.py add --slug S --goal "..." --property "..." --done-when "..." --risk-path P`
   Pass `--risk-path` once per path. Leave out `--tier` and `--status`: the script makes a card high tier when a
   risk path matches forge.toml's high_risk, puts low tier in ready and high tier in needs_you. Use
   `--status backlog` only for cards Glenn wants held.
5. Finish with `py -3.12 .claude/kit/board.py list` and say how many went to ready and how many to needs_you.

Never edit board.toml by hand; only the scripts move cards.
