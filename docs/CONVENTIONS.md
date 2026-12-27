# spec_agents — Canonical Conventions

What `spec_agents` expects of itself and of its consumers. These are the
defaults for `spec_agents`, `personal_os` and every app made with
`scripts/new_repo.py`. Deviations should be justified per-repo, not
adopted casually.

**Authoritative architectural posture** lives in
[../../planning/v2-charter.md](../../planning/v2-charter.md) (the v2
charter, committed 2026-05-20): library mode for `spec_agents`,
propagation tiers (Skill → MCP → Plugin → Sibling app), the five planes
vocabulary, the two-altitude discipline. This file encodes the
operational implications.

**Drift discipline** lives in
[../../planning/agent-task/agent-templates/lenses/drift-audit.md](../../planning/agent-task/agent-templates/lenses/drift-audit.md):
run it at session start and task close.

XR-006 executed 2026-05-20: `AGENTS.md` is the canonical session-start
doc per repo; `CLAUDE.md` is a one-line pointer stub. This
`CONVENTIONS.md` has one mirrored copy, in `personal_os`, verbatim except
for the "public surface" relative path. When updating, update both
copies together. The drift-audit lens flags divergence.

---

## Language and runtime

- **Python ≥ 3.12.** Use modern syntax (`str | None`, `match`, parametric
  type aliases). No `typing.Optional`, no `typing.List`.
- **Type hints are not optional.** Every public function annotates its
  signature; pyright runs in CI in its default mode, which does not flag a
  missing annotation, so review catches those.

## Lint and format

- **Ruff** with this profile (also in `pyproject.toml`):
  - `line-length = 100`
  - `target-version = "py312"`
  - `select = ["E", "F", "I", "UP", "B", "SIM"]`
  - `ignore = ["E501"]` (line length warnings ignored — ruff-format is the truth)
- **Ruff-format** is the formatter. Never hand-format.
- **Pyright** in its default mode for `src/`, run in CI. Each repo has its own
  config, checked in with its `pyproject.toml`.
- **Toolchain pins** (stack-tooling-1, 2026-09-10): `ruff==0.16.6` and
  `pyright==1.1.411`, exact in `pyproject.toml` `[dev]`; `ruff-pre-commit` rev
  `v0.16.6` and `pre-commit-hooks` `v6.0.0` in `.pre-commit-config.yaml`; the same
  ruff/pyright pins in `ci.yml`. Bump all three files together — the planning
  conformance column `ruff pin=hook` fails when pyproject and the hook disagree.

## Pre-commit

Minimum hook set across the stack:

- `ruff` (with `--fix`) and `ruff-format`
- `detect-secrets` against a per-repo `.secrets.baseline`
- `pre-commit-hooks`: trailing-whitespace, end-of-file-fixer, check-yaml,
  check-toml, check-merge-conflict, check-added-large-files (500KB cap),
  detect-private-key

Pyright is intentionally **not** in the hook by default — it lives in CI
(XR-008) to keep commits fast. Consumers may add it if they like.

## Public surface (what consumers depend on)

Documented in [`spec_agents/AGENTS.md`](../AGENTS.md). Do not break the
listed symbols without a version bump and coordination with consumers.
Pinned in [`spec_agents/docs/CURRENT_STATE.md`](CURRENT_STATE.md).

## Message and data contracts

- **Pydantic v2 for all cross-boundary types** (`spec_agents.messages`).
  Validators encode invariants (e.g. `invalidation_conditions` non-empty).
- **Dataclasses for internal DTOs** (`RawMetricIn`) — no validation overhead
  where the caller is trusted code.
- **Generic agent message protocol does not change without a version bump.**
  Stored agent outputs reference the schema by structure; a breaking change
  invalidates the corpus.

## Storage

- **SQLAlchemy 2.0+** with the 2.0 select API (`session.execute(select(...))`),
  not the legacy `query()` API.
- **No dialect-specific imports** outside dialect-check guards. Writes stay
  Postgres-portable.
- **Idempotent ingestion is non-negotiable.** Use `UniqueConstraint` +
  per-row savepoints (`session.begin_nested()`); never `INSERT … ON DUPLICATE`
  except behind a dialect guard.

## Logging

- **structlog** with the JSON-capable processor chain (`spec_agents.logging.configure_logging`).
- No `print()` in library code. No bespoke loggers.
- Never log secret values. Never log full request bodies that may contain PII.

## Adapter pattern

- Every data source inherits from `spec_agents.ingestion.adapters.base.Adapter`.
- Subclasses set the five class attributes: `source`, `source_version`,
  `expected_cadence`, `staleness_threshold`, `priority`.
- `fetch()` returns `list[RawMetricIn]`; raises on unrecoverable errors;
  callers handle retry.
- One adapter per (source, asset) pair. No multi-source adapters.

## Lens pattern (knowledge layer)

- Lenses are named, focused extracts from reference docs. ~3000–6000 chars
  (~750–1500 tokens) each.
- Header-anchored, not character-range — stable across doc edits.
- Composed by agents based on the data they're reasoning about; prefer
  specificity over breadth.

## Testing

- **pytest** with `testpaths = ["tests"]` in `pyproject.toml`.
- Smoke tests guard the public surface (see `tests/test_imports.py` for the
  template).
- No live API calls in unit tests. Integration tests are marked
  `@pytest.mark.integration` and excluded from the default run.
- Tests must run without network access. Use `tmp_path` for filesystem,
  in-memory SQLite for storage, fixtures for HTTP responses.

## Secrets

- **Never** commit secrets. `detect-secrets` enforces this at commit time.
- Secrets live in the OS keyring (service `claude-stack`); read them with
  `spec_agents.secrets.get_secret`. It falls back to an environment variable of
  the same name, which a local `.env` (gitignored) may supply.
- Rotation cadence: 90 days (calendar reminder per XR-002).

## When in doubt

Match what `spec_agents` itself does. If `spec_agents` is wrong, fix it
here first, then propagate. This file is the truth; consumers should not
fork conventions silently.
