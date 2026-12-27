# spec_agents

Shared Python parts for apps that ingest data, run agents and produce a report,
plus the script that starts a new app. It is a library: apps call it, it runs
nothing by itself.

## Parts

- `spec_agents.agents` — agent primitives: critic, verifiers, plan-then-act, parallel map
- `spec_agents.budget` — worker-pool sizing and a below-normal process priority
- `spec_agents.caching` — prompt-cache blocks and warm-then-fan-out
- `spec_agents.eval` — replay and score past runs, live or through the Batch API
- `spec_agents.ingestion` — `Adapter`, the base class for data sources
- `spec_agents.knowledge` — lenses: named extracts from reference docs for prompts
- `spec_agents.logging` — structlog setup (`configure_logging`)
- `spec_agents.messages` — Pydantic message types for agent communication
- `spec_agents.secrets` — `get_secret`: OS keyring first, then the environment
- `spec_agents.storage` — SQLAlchemy engine and session helpers
- `spec_agents.testing` — throwaway SQLite sessions for tests
- `spec_agents.tui` — dashboards from declarative blocks, in the terminal or as offline HTML
- `spec_agents.usage` — Anthropic price table and `model_cost_usd`

## Installing

```
pip install -e /path/to/spec_agents
```

## Making a new app

```
py -3.12 scripts/new_repo.py NAME --dest DIR
```

Writes the app to `DIR/NAME`. What it and every app follow:
[docs/CONVENTIONS.md](docs/CONVENTIONS.md).

## Provenance

Extracted 2026-05-12 from `c:\Users\ghendrick\spectacular\` after the
spec_report architecture stabilized.
