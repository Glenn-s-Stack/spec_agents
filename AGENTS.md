# AGENTS.md — spec_agents

<!-- planning:reading-order methodology=2026-12-22 — canonical body: planning/agent-task/agent-templates/agents-reading-order.md; do not hand-edit -->
> **Fresh session?** Work in this repo runs on the Forge kit (`../forge-v2`). A card lives in
> `.claude/forge/board.toml`; the runner (Task Scheduler "Forge runner") builds one card per
> worktree, `close.py` checks it and the gate merges it. A builder reads this file's operating
> sections and its card, nothing more. Read the rest **by name, when you need it**:
> `docs/CURRENT_STATE.md` for this repo's snapshot,
> [../planning/CURRENT.md](../planning/CURRENT.md) for the line's state (generated),
> [../planning/STANDING_FACTS.md](../planning/STANDING_FACTS.md) for the stack's rules.
> The old harness is retired: no `.agent/tasks/` specs, no `agent-task new`, no `/sprint-close`,
> and no asking which sprint. Python is `py -3.12 -X utf8`, never bare `python`. Tests run with
> one pytest worker, and nothing starts while RAM is at 70% or more. A doc you find wrong is
> fixed or reported, never worked around; never fake green.
<!-- /planning:reading-order -->

---

## Discipline gate — READ BEFORE ANY CODE CHANGE

**Do not make code changes without an active task spec** at `.agent/tasks/<id>.md`. The spec is the contract; freestyle execution produces no audit trail and is the failure mode `planning/archive/v1-state-report.md` was written to surface. Two cases:

1. **Spec exists** (operator ran `agent-task new <id> <type>`, branch is `agent/<id>`): proceed within the spec's `files.touched`, write `.agent/verifications/<id>.md` when done.
2. **No spec; operator gives ambiguous direction** ("go", "do option 1", "make X work"): your first response is *"what's the task spec? running `agent-task new` for that?"* — not direct execution.

The operator may explicitly waive (*"skip the spec for this drift fix"*). Trivial single-file doc edits and chore commits don't need a spec.

**Before complex inline work, match the task to available subagents.** `Plan` for planning tasks (the planning lens requires the spawn), `Explore` for file-location and reference searches (architecture-review / bug-fix / refactor lenses recommend it), `general-purpose` for multi-step research across the repo (security-review prefers it). Each lens names the subagent it expects — read the lens at session start and check before working inline. The default of "do not spawn subagents unless asked" is overridden by the lens's `Subagent integration` section.

A pre-commit hook on `agent/*` branches enforces this mechanically — commits without `.agent/tasks/<id>.md` are rejected. Bypass with `--no-verify` only when the operator has waived.

See `../planning/archive/dev-env-handoff.md` ("Prompts are soft; protocols are hard") and `../planning/archive/v1-state-report.md` for the rationale.

---

## Session-Start Protocol

When starting a new session on spec_agents, do these five things before
proposing or executing any work:

1. **Read [docs/CURRENT_STATE.md](docs/CURRENT_STATE.md)** — snapshot of where things are right now (commit, tests, public surface, active task).
2. **Read [../planning/SYSTEM.md](../planning/SYSTEM.md) §11** — SA-* and XR-005 task definitions for this repo.
3. **Drift check** — quick scan of `CURRENT_STATE.md` master commit vs `git log --oneline -1` and decisions section vs `planning/HANDOVER.md`. If drift found, fix the doc *first*. See [drift-audit lens](../planning/agent-task/agent-templates/lenses/drift-audit.md).
4. **Verify the build:** importable surface check (`python -c "import spec_agents"` should succeed); `python -m pytest -q` should match the test count in CURRENT_STATE.md.
5. **Verify git is clean:** `git status --short` should be clean (or only show expected untracked files).
6. **Ask the operator which task to work on** — don't assume.

If you find drift between CURRENT_STATE.md and reality, **fix the doc first** before doing other work. CURRENT_STATE.md is the contract.

---

## Repo-specific notes

`spec_agents` is the foundation library extracted from `spectacular` on 2026-05-12.
Domain-agnostic agent + adapter primitives consumed by `spectacular`, `personal_os`,
and (eventually) `photo_archive` + `dictionary`.

**Library mode is committed** (v2 charter, 2026-05-20). The kernel does not
autonomously orchestrate — primitives are functions agents call. Don't propose
framework-mode shapes for SA-002 / SA-003 / SA-004 without operator-initiated
reopening of the posture question.

## Current state

Released through **v0.12.0** (the methodology band SA-002/003/004 + eval/batch +
caching + parallel + secrets + tui all shipped). See
[docs/CURRENT_STATE.md](docs/CURRENT_STATE.md) for the live snapshot (commit,
tests, pre-commit posture) and the authoritative current version.

## Public surface — do not break

- **Adapter ABC** (`spec_agents.ingestion.adapters.base.Adapter`)
- **Knowledge layer** (`spec_agents.knowledge.lenses`) — note: no `.agents.` prefix, and there is no `.memory` submodule
- **DB helpers** (`spec_agents.storage`)
- **Structured logging** (`from spec_agents.logging import configure_logging`) — flat module, not `logging.setup`
- **Pydantic message types** (`spec_agents.messages`)
- **Usage / pricing** (`spec_agents.usage`) · **Budget** (`spec_agents.budget` — `workers`, `below_normal`) · **Caching** (`spec_agents.caching` — `cached_text_block`, `warm_then_fan_out`) · **Secrets** (`spec_agents.secrets.get_secret`) · **TUI** (`spec_agents.tui` — `View`, `render_rich`, `render_html`)
- **Agent primitives** (`spec_agents.agents` — `critic`, `verifiers`, `plan_then_act`, `parallel.map_agent`) · **Eval** (`spec_agents.eval` — `run_eval`, `batch`)

**Consumers pin via git URL** (XR-005, 2026-05-20):

```toml
"spec-agents @ git+https://github.com/picnc6uy/spec_agents@v0.12.0",
```

For local dev, override the pin in the consumer venv:
`pip install -e ../spec_agents`. This is the standard pattern when iterating
on a kernel change before cutting a new tag.

Don't ship breaking changes to the public surface without (a) bumping
`pyproject.toml` version, (b) tagging the new release, (c) updating the pin
in `spectacular` and `personal_os`. Each surface change is now an explicit
version event, not implicit drift.

## Dependencies

Pinned in `pyproject.toml`: anthropic, requests, pydantic, sqlalchemy, structlog.
Dev: pytest, pytest-cov.
