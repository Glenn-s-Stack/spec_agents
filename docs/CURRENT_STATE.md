# spec_agents — Current State Snapshot

This file is the **first thing** to read at the start of a new session.
It answers "where are we?" in 60 seconds. Keep it short. Update it when
material things change.

---

<!-- generated:repo-facts (do not hand-edit) -->
_Machine-written by planning `scripts/daily_drift_report.py`; refreshed by the
daily run. Hand edits here are overwritten. Judgment lives below, under `## As of`.
The branch line names the last commit that is NOT one of this block's own refreshes
— what last shipped, not when the job ran; `git log -1` is authoritative.
`generated:` marks when these facts last CHANGED, not when the job ran._

- **branch** `master` @ `c54a3d2` fix(template): review fixes for new_repo.py (kit-template-1) · 2026-10-14
- **tests** 183 (static `def test_` count)
- **pins** ruff 0.16.6 · pyright 1.1.411 · spec_agents: not a consumer
- **scaffold** .agent/ ok (tasks, verifications, lenses, both templates)
- **agent/\*** none

generated: 2026-10-24
<!-- /generated:repo-facts -->

## As of 2027-01-01 - 13 cards merged since 2026-12-26; kit v0.6.57

Written by the driver from git at 01:56 (main e549c20). Cards merged since 2026-12-26, oldest first: sa-prices-56, sa-bump-consumers-commit-pin, sa-release-0-13, ship-sa-dependabot-actions, sa-docs-true, sa-starter-test-runs-in-gate, ship-sa-template-start-version, ship-sa-template-paths, sa-lens-fence-not-header, sa-tui-rich-text-not-markup, sa-lens-reads-bom-and-other-encodings, sa-tui-negative-bars, sa-verify-crash-names-rule-fails-always. Kit v0.6.57 installed (forge-v2 9c9d0db). The test count was not measured for this entry. The sections below this line are older and unchanged.

## As of 2026-12-26 - kit v0.6.54 and wave 1 cards

The Forge kit goes from v0.6.51 to v0.6.54, and spec_agents is back on the runner list for three cards of the hand-off
2026-12-26-lift-all-apps (wave 1): `sa-prices-56`, `sa-release-0-13` and `sa-bump-consumers-commit-pin`. No release is
cut and no app is moved to a new version by these cards; the tag and the bump stay driver steps.

## As of 2026-12-25 - the retired harness is out of the new-app template

`scripts/new_repo.py` no longer writes `.agent/` (task and verification templates, lenses), the `check_agent_task_spec.sh`
script with its commit hook, or the "task spec first" text in AGENTS.md. The harness they served was frozen on 2026-10-11.
A new app still gets the two drift scripts, the reading-order block and the Forge kit. The 2026-10-14 entry below is history.

## As of 2026-12-22 - AGENTS.md reading-order banner

AGENTS.md carries the new reading-order block from planning 62eebdcc: the Forge kit (board, runner, close.py, gate) replaces the retired `.agent/tasks` harness; `py -3.12 -X utf8`, one pytest worker, nothing starts at 70% RAM. No code change; master at c9e9bd5 before this commit.

## As of 2026-11-17 - claude-fable-5-2 priced

`PRICING_USD_PER_MTOK` gains `claude-fable-5-2` ($8/$40, cache write 10.00, read 0.20 flat; pricing
page read 2026-11-17), the successor to Fable 5.1 at a lower price. Before this, `model_cost_usd`
raised `KeyError` for it. Three new tests in `tests/test_usage.py` (186 static). A new planning
check, `scripts/check_model_freshness.py`, now compares this table against the bundled model list
and the pricing page, so the next model launch is flagged instead of found by hand.

## As of 2026-10-14 - kit-template-1 implemented

`scripts/new_repo.py NAME --dest DIR` (stdlib only) writes DIR/NAME as a new stack repo and makes
its first commit on `main`: `src/<pkg>/` with one module, one test, pyproject (ruff 0.16.6 and
pyright 1.1.411 pinned, spec-agents pinned to the newest `v*` tag of this repo, `pythonpath =
["src"]`, ruff `extend-exclude = [".claude"]`), the stack's `.pre-commit-config.yaml`, AGENTS.md +
CLAUDE.md stub + `docs/`, CI workflow, `.secrets.baseline`, `.gitattributes`, and the `.agent/`
scaffold. Our files live in `templates/new_repo/*.tmpl`. The drift scripts, verification/task
templates, lenses and the AGENTS.md reading-order block are NOT duplicated here: the generator
copies them from `planning/agent-task/` (CRLF folded to LF) so planning stays the one authority.
Then `git init -b main`, the Forge v2 kit install (`~/forge-v2/kit/install.py`), commit. No
remote, no network. Property test: `tests/test_new_repo.py::test_generated_repo_passes_its_own_gates_on_first_commit`
(marker `slow`, skips when git/pre-commit/planning/forge-v2 are absent). Still red for a new repo in
planning's conformance matrix: `repo-facts` (the daily job writes it) and `backed up` (no remote),
and the repo is not in `CANONICAL_REPOS` until an operator adds it. Verification:
`.agent/verifications/kit-template-1.md`.

## As of 2026-10-09 - sa-prices-55-1 implemented

`PRICING_USD_PER_MTOK` now prices `claude-opus-5-5` ($4/$20, cache write 5.00, read 0.20),
`claude-sonnet-5-5` ($2/$10, write 2.50, read 0.10) and `claude-haiku-5-5` ($0.10/$0.50,
write 0.125, read 0.01), read from the pricing page 2026-10-09. Opus/Sonnet 5.5 cache reads
are the flat 0.05x figures, not 0.1x. Haiku 5.5 is priced per request: a prompt
(input + cache creation + cache read) over 100,000 tokens is billed at
`LONG_PROMPT_PRICING_USD_PER_MTOK` for all its tokens. `model_cost_usd` takes ONE request's
tokens; `map_agent` now sums per-call costs. Unknown ids (incl. dated 5.5 ids) still raise
KeyError; `DEFAULT_PARALLEL_MODEL` is unchanged.

## As of 2026-10-02 - spec-agents-budget-1 shipped

`spec_agents.budget` is new: `workers(explicit=None)` sizes a fan-out pool (the argument, then
`SPEC_AGENTS_WORKERS`, then `max(1, os.cpu_count() - 4)`; a bad explicit value raises
ValueError) and `below_normal()` lowers the process's own priority (never raises; returns
False on refusal). `warm_then_fan_out` (`caching.py`) and `map_agent` (`agents/parallel.py`)
now default `max_workers` to None and size the pool from `workers()`; a caller passing
`max_workers` gets today's pool. Nothing inside spec_agents calls `below_normal()`.
Verification: `.agent/verifications/spec-agents-budget-1.md`. No version bump and no consumer
bump: the consumers stay on v0.12.0 (operator cut, 2026-10-02).

## As of 2026-09-16 — crs2-pricing-and-cache-doc-1 shipped

Both defects the 2026-09-15 spec named are fixed on `master`: `88e1ee8` adds the
`claude-opus-5` / `claude-sonnet-5` / `claude-fable-5-1` rows to `PRICING_USD_PER_MTOK`
and renames the misleading "cross-tier caching" docstring; `7095718` and `8512714`
are the R1 review fixes. Verification: `.agent/verifications/crs2-pricing-and-cache-doc-1.md`
(ready-to-merge; closed 2026-09-16, recorded in planning's harness-freeze log). No
version bump: no public-surface change. The repo is otherwise **maintain-only**; it is
the last public repo in the stack and goes private once the `SPEC_AGENTS_TOKEN`
fine-grained PAT exists (planning `decisions/2026-09-repo-review-and-slimdown.md` §2a).

## As of 2026-09-15 — spec drafted for crs2-pricing-and-cache-doc-1

Task spec only (no code change yet): `.agent/tasks/crs2-pricing-and-cache-doc-1.md`
targets two live defects — `PRICING_USD_PER_MTOK` (usage.py) has no rows for
`claude-opus-5` / `claude-sonnet-5` / `claude-fable-5-1`, and `parallel.py`'s
`cached_prefix_text` docstring is headed "Cross-tier caching" but Anthropic
prompt caches are model-scoped, so the docstring's own example (cheap-tier
breadth, expensive-tier confirm) would not actually share a cache.

## As of 2026-09-10 — toolchain refresh (stack-tooling-1)

Stack-wide pin bump, no behaviour change: ruff + pyright (current pins in the
generated block above), pre-commit-hooks v6.0.0, actions/checkout@v7 +
setup-python@v7, and the canonical six-line `.gitattributes` line-ending policy
(evidence: planning `.agent/verifications/stack-tooling-1.md`).

## As of 2026-09-05

Maintain-only per the focus pivot; content below is current as of the v0.12.0
release.

**Release:** **v0.12.0 tagged + pushed** — bundles the `tui` kit (Rich + offline-HTML
+ Textual `record_browser` targets) and `secrets.get_secret()` (keyring-first, env
fallback) on top of v0.11.x (corpus-first caching hooks, `verify()` fail_severity
guard). v0.11.0 + v0.11.1 were also back-tagged today at their exact commits
(`b9d7503`, `39c5bb9`). `__init__.__version__` re-synced to pyproject (had lagged at
"0.10.0" since v0.10.1). Consumers pin via
`spec-agents @ git+https://github.com/picnc6uy/spec_agents@v0.12.0`; `textual` is an
optional extra (`spec-agents[textual]`) — the kit imports it lazily.

---

## As of 2026-06-02

**Latest landing:** `spec_agents.tui` — a reusable, target-agnostic terminal-UI
kit. Declarative blocks (`View`, `Badge`/`Badges`, `BarRow`/`BarTable`, `Note`,
`Table`) are described once and rendered to either a Rich terminal view
(`render_rich`) or a self-contained OFFLINE HTML page (`render_html`, inline CSS
only — no `src=`/`<script>`/CDN). Operationalizes the house style in
`planning/terminal-output.md` (semantic tones good/warn/bad/neutral;
right-justified numbers; 28-cell unicode bars; shared utf-8 / non-legacy
Console). `rich` is imported lazily so importing the kit needs no extra deps.
First consumer: `planning/scripts/cost_reconcile.py` now builds its dashboard via
`build_view(report)` and delegates both `--tui` and `--html` to the kit (its 55
tests unchanged + green). **Tests:** 121 passing (103 prior + 18 new
`tests/test_tui.py`).

**Prior landing:** `verify-fail-severity-guard` (**v0.11.1**, bug-fix) — `verify()` now
validates `fail_severity` at entry and raises `ValueError` on an unknown threshold.
Previously a typo'd `fail_severity` ranked 99, so no real issue met it and verification
silently returned `passed=True` (a check that couldn't fail). Issue severities keep the
safe asymmetry (unknown ranks highest → fails). Signature unchanged. Found by the
code_review_swarm dogfood review of this repo.

**Prior landing:** `code-review-swarm` sprint A (**v0.11.0**) — two additive,
backward-compatible caching hooks so one large corpus can be cached **once and
read across many calls** (the cross-lens, same-tier cases):

- `map_agent(..., cached_prefix_text=...)` — when given, the corpus becomes the
  sole *leading* cached block and `shared_system_text` trails it *uncached*, so a
  breadth pass and a confirm pass over the same corpus **on the same model**
  share one cache entry (prompt caches are model-scoped; a cross-tier pairing
  still pays `cache_creation` on the second call, not `cache_read`).
  Default `None` preserves the original single-cached-block behavior.
- `critique(..., lens_first=True)` — places the cached lens block *before* the
  rules block, so a synthesizer and its paired challenger (different rules, same
  corpus) reuse one cached lens. Default `False` preserves rules-first ordering.

Foundation for `planning/scripts/code_review_swarm.py` (sprint B; design:
`planning/architecture-reviews/2026-06-01-code-review-swarm-design.md`).
**Tests:** 103 passing · pinned ruff 0.8.4 check+format clean · pyright 1.1.360
strict clean. Bump version on any further public-surface change.

---

## As of 2026-05-28

**Master commit:** `usage-cost-fn: add spec_agents.usage — single-source pricing` (HEAD after ff-merge of the usage-cost-fn branch). Recent landings 2026-05-28: lens-validator (v0.7.0), conftest sys.path, version sync, pyright config fix (`strict = []`), Opus 4.8 docstring migration, and **usage-cost-fn (v0.8.0)**. Kernel-freeze posture remains; this `usage` add is an operator-approved freeze exception (single-source pricing function) per the 2026-05-28 comprehensive review Open Q3.

**Tag:** `v0.8.0` (2026-05-28, adds `spec_agents.usage`:
`model_cost_usd()` + `PRICING_USD_PER_MTOK` — single source of truth for
Anthropic token→USD cost across the stack). Prior: `v0.7.0`
(`LensLoader.validate()` + `ValidationIssue`). Consumers pin via
`spec-agents @ git+https://github.com/picnc6uy/spec_agents@v0.8.0`.
Bump version on any further public-surface change.

**Pushed to:** `picnc6uy/spec_agents` (private GitHub).

**Tests:** 73 passing in ~1.5s · ruff + ruff-format clean.
Surface coverage: imports, Adapter ABC contract enforcement, LensLoader
header-anchored extraction, AgentMessage falsifiability invariant,
`spec_agents.testing.db` (XR-009), `spec_agents.agents.critic.critique`
(SA-002), `spec_agents.eval.run_eval` + `aggregate_numeric` (XR-010),
`spec_agents.agents.verifiers` (SA-003), and
`spec_agents.eval.batch.submit_batch` + `wait_for_batch` +
`fetch_results` + `build_invoker` (round-trip through `run_eval` with
stubbed SDK; missing-result + errored-result paths) per XR-011.

**Pre-commit:** `ruff` (with `--fix`) · `ruff-format` · pre-commit-hooks
(trailing-whitespace, end-of-file-fixer, check-yaml, check-toml,
check-merge-conflict, large-files, private-key) · `detect-secrets`
v1.5.0 with seeded `.secrets.baseline`. Pyright runs in CI (XR-008),
not in the hook.

**CI:** canonical workflow per XR-008 (Python 3.12; pip install -e
`.[dev]` + pinned ruff/pyright/detect-secrets; ruff check + format;
pyright (default mode — `strict = []`, not strict; corrected 2026-05-28
doc-honesty sweep); detect-secrets-hook against baseline; pytest).
`pyright==1.1.360` is now also pinned in the `dev` extra so a local
`.[dev]` reproduces CI's type-check (spec-agents-pyright-pin, Open Q5).

**Conventions:** [docs/CONVENTIONS.md](CONVENTIONS.md) declares the
standards expected of consumers and is mirrored into `spectacular` and
`personal_os` (XR-006 executed 2026-05-20).

---

## Public surface — do not break

- **Adapter ABC** (`spec_agents.ingestion.adapters.base.Adapter`)
- **Knowledge layer** (`spec_agents.knowledge.lenses`: `Lens`,
  `LensSection`, `LensLoader`, `ValidationIssue`). `LensLoader.__init__`
  eagerly validates all `(lens, section)` triples and emits
  `log.warning("knowledge.lens_validation_issue", ...)` per broken
  reference (`doc_missing` or `header_missing`); callers can also call
  `loader.validate() -> list[ValidationIssue]` directly. Warning-mode:
  never raises. (Added 2026-05-28, spec-agents-lens-validator,
  closes Move 1 of D-citations-files-pdf DECLINE.)
- **DB helpers** (`spec_agents.storage`)
- **Structured logging** (`spec_agents.logging`)
- **Pydantic message types** (`spec_agents.messages`: `AgentMessage`,
  `EnsembleResult`, `EvidenceItem`, `Direction`)
- **In-memory test fixture** (`spec_agents.testing.db`:
  `in_memory_engine`, `in_memory_session`) — XR-009
- **Critic primitive** (`spec_agents.agents.critic.critique`) — SA-002.
  `lens_first=True` (v0.11.0) flips to lens-before-rules for shared-lens caching.
- **Parallel map** (`spec_agents.agents.parallel.map_agent`, `MapResult`,
  `MapUsage`) — warm-then-fan-out fan-out with usage/churn rollup.
  `cached_prefix_text=...` (v0.11.0) puts a stable corpus in the sole leading
  cached block for cross-call reuse.
- **Eval harness** (`spec_agents.eval`: `run_eval`, `aggregate_numeric`,
  `EvalRun`, `EvalResult`, `Invoker`, `Scorer`) — XR-010
- **Verifier helpers** (`spec_agents.agents.verifiers`: `verify`,
  `verify_schema`, `verify_evidence`, `VerifierIssue`,
  `VerificationResult`, `Verifier`) — SA-003
- **Batch-API wrapper** (`spec_agents.eval.batch`: `submit_batch`,
  `get_batch_status`, `wait_for_batch`, `fetch_results`, `build_invoker`,
  `BatchResult`) — XR-011
- **Plan-then-act orchestration**
  (`spec_agents.agents.plan_then_act.plan_then_act`,
  `PlanThenActResult`) — SA-004
- **Usage pricing** (`spec_agents.usage`: `model_cost_usd`,
  `PRICING_USD_PER_MTOK`) — single source of truth for Anthropic
  token→USD cost. Pure function; raises `KeyError` on unknown model.
  (Added 2026-05-28, usage-cost-fn, v0.8.0.)

Consumers pin via the git-URL pattern in their `pyproject.toml`
(XR-005). For local dev, override with `pip install -e ../spec_agents`.

## What Works End-to-End

Public surface imports cleanly; every covered primitive round-trips
through its documented contract in the smoke-test suite. The critic
primitive specifically is exercised against a stub Anthropic client —
live-API behavior is owned by consumers (spectacular's brief_critic
regression suite).

## What's Stubbed / Deferred

- **`spec_agents.consolidation`** — runtime "dream" / memory consolidation
  primitive named in the v2 charter. Waits for Brier baseline + critic.

## Active Sprint

⬜ Foundation pass closed (XR-001/3/5/6/8/9, SA-001, POS-001). Methodology
band has five shipped primitives so far: SA-002 (critic, v0.2.0), XR-010
(eval harness, v0.3.0), SA-003 (verifiers, v0.4.0), XR-011 (batch
wrapper, v0.5.0), **SA-004** (plan-then-act, v0.6.0). Library-mode
posture proven across critic call, harness loop, zero-token checks,
async fanout, and two-call orchestration.
_The "Next-3" that used to sit here (POS-003, SR-006, T-033) is retired,
2026-09-16: POS-003 shipped in personal_os on 2026-05-20, and the other two belong
to a 2026-06 priority ranking planning retired on 2026-09-16 ("priorities are
decided at work time"). This repo carries no queued work; it is maintain-only._

## Known Issues / Cleanup Items

- `agent-task` workflow contracts live in `planning/agent-task/`, not
  mirrored into this repo's docs. Considered acceptable: that workflow
  is cross-repo, not spec_agents-specific.

## How To Resume Work

1. `cd c:/Users/ghendrick/spec_agents`
2. Read this file (you just did)
3. Read `AGENTS.md` for the session-start protocol
4. Drift check: compare `git log --oneline -1` against this repo's line in
   the generated stack-state block in `planning/START_HERE.md` (HEAD + test
   count are machine-written there). If this file's prose disagrees, trust
   git + the block and fix the prose.
5. `python -m pytest -q` should pass. Don't match a hand-typed count — the
   exact figure is `python -m pytest --collect-only -q | tail -1`, and the
   stack-state block carries the at-a-glance number.
6. Read `planning/SYSTEM.md` §11 for SA-* and XR-010 scope
7. `git status` should be clean
8. Ask the operator which task to work on

## How To Update This File

Edit it when:

- A task ships that changes commit / tests / public surface
- A new public symbol is added or removed (also: bump version, tag,
  update consumer pins)
- A new known issue is discovered or resolved

Commit the update with the change that caused it. The drift-audit lens
(`planning/agent-task/agent-templates/lenses/drift-audit.md`) catches
divergence at session start and task close.
