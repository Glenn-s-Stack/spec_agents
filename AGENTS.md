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

## What this repo is

Shared Python parts for agents and data adapters, plus `scripts/new_repo.py`, which starts a new app repo to the
ship-ready standard. It is a library: its functions are called, it never runs agents by itself. Changing that is
Glenn's decision. Maintained only; the version is in `pyproject.toml`, the state in `docs/CURRENT_STATE.md`.

## Public surface — do not break

- **Adapter ABC** (`spec_agents.ingestion.adapters.base.Adapter`)
- **Knowledge layer** (`spec_agents.knowledge.lenses`) — note: no `.agents.` prefix, and there is no `.memory` submodule
- **DB helpers** (`spec_agents.storage`)
- **Structured logging** (`from spec_agents.logging import configure_logging`) — flat module, not `logging.setup`
- **Pydantic message types** (`spec_agents.messages`)
- **Usage / pricing** (`spec_agents.usage`) · **Budget** (`spec_agents.budget` — `workers`, `below_normal`) · **Caching** (`spec_agents.caching` — `cached_text_block`, `warm_then_fan_out`) · **Secrets** (`spec_agents.secrets.get_secret`) · **TUI** (`spec_agents.tui` — `View`, `render_rich`, `render_html`)
- **Agent primitives** (`spec_agents.agents` — `critic`, `verifiers`, `plan_then_act`, `parallel.map_agent`) · **Eval** (`spec_agents.eval` — `run_eval`, `batch`)

**personal_os and arbiter pin a full commit** of `Glenn-s-Stack/spec_agents` in their `pyproject.toml`; planning's
`scripts/check_stack_conformance.py` checks personal_os, and arbiter's own test checks arbiter. The older spectacular and
photo_archive still pin the tag `v0.12.0`. A change that breaks the public surface needs a new version, a tag, and a new pin
in personal_os and arbiter: `scripts/bump_consumers.py` points their pins at the tag's commit.

## Gates

`py -3.12 -m pytest -q`, `py -3.12 -m ruff check .`, `py -3.12 -m ruff format --check .`, `py -3.12 -m pyright`.
pytest puts this checkout's `src/` first. Any other Python command needs `PYTHONPATH=src`, or it runs the installed 0.12.0 copy.
