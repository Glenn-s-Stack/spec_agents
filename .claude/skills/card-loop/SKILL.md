---
name: card-loop
description: Start the Forge card loop, which pulls ready cards through build, check, review, gate and merge.
argument-hint: "[max cards] [repo folder]"
disable-model-invocation: true
---

Start the card loop for this repo. The scheduled task runs this through `run_loop.py` and `claude -p`, so nobody is
watching: never ask a question, take the default.

1. The arguments are: $ARGUMENTS. The first word is the max cards (3 if there is none); everything after it is the
   repo folder. Only when no folder is given, run `git rev-parse --show-toplevel` and use that folder. The scheduled
   run always gives both, so its one tool call is the Workflow call.
2. Call the Workflow tool with the saved workflow name `card-loop` and args as a JSON object (not a string):
   `{"repo": "<repo folder>", "maxCards": <max cards>}`. The workflow itself checks the repo, the
   board and the brake, and moves every card through the kit scripts. Don't move cards or edit board files yourself.
3. The workflow runs in the background. Wait for its completion notification before you finish; don't start a
   second run, and don't do the cards' work yourself while it runs.
4. Reply in at most 8 lines from its result: cards done, parked (with reasons), returned to ready, gates and their
   status, and a last line `stopped: <reason>` only if it stopped early.
