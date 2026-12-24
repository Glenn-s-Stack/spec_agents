---
name: sprint-review
description: End-of-sprint numbers from the Forge ledger and board, what went to needs_you and why, and a proposed next goal.
argument-hint: "[sprint start date, YYYY-MM-DD]"
disable-model-invocation: true
allowed-tools: Read, Bash(py -3.12 .claude/kit/board.py *)
---

Review the sprint that started on $ARGUMENTS (empty means the whole ledger). Run from the repo root.

1. Run `py -3.12 .claude/kit/board.py stats --since <date>` (leave out `--since` when no date was given). Report
   its numbers as printed and say when one looks wrong; don't recount.
2. Print this table, with "none yet" where a number is null:

   | Number | This sprint | Target |
   | --- | --- | --- |
   | Cards done | cards_done | |
   | First pass | first_pass as % | at least 70% |
   | Launches per card | launches_per_card | at most 1.2 |
   | Minutes per card | minutes_per_card | |
   | Stalls (no move for 1 h) | stalls | none |

3. List each needs_you card with its notes, sorted into: high tier waiting for approval, parked after a failed
   fix round, and anything else. One line each.
4. Read DONE.md and propose the next sprint goal: 1-5 lines not yet done, with one sentence on why these next.
   If a target was missed, say which kit change between sprints might fix it. Don't make the change.

At most 40 lines. No files written.
