"""Verifier helpers (library-mode, SA-003).

Pure-function checks that catch errors without spending tokens. Per the
v2 charter, this is the "eliminate API calls" lever: whenever a check
can be expressed deterministically against local data, prefer it over a
critic call.

Two conceptual flavors (the brief calls them "two flavors"):

- **Schema verifiers** — business rules beyond what Pydantic enforces.
  Examples: "if verdict is approved then revision_guidance must be
  empty", "probabilities sum to 1.0", "every claim has at least one
  invalidation_condition".
- **Evidence verifiers** — does each citation in the output resolve
  against the source data? This generalizes spectacular's
  `build_claim_lineage` pattern. Examples: "every signal cited in the
  brief exists in the processed signal data", "every doc reference in
  the lens output corresponds to a real header in the reference doc".

Both flavors share the same kernel loop and the same `VerifierIssue` /
`VerificationResult` types. The convenience wrappers `verify_schema` and
`verify_evidence` exist just to match the brief's two-flavor naming —
consumers who want maximum flexibility can compose closures and call
`verify()` directly.

Typical consumer:

    from spec_agents.agents.verifiers import (
        VerifierIssue, verify_schema, verify_evidence,
    )

    def all_claims_have_invalidation(brief: dict) -> list[VerifierIssue]:
        out = []
        for i, c in enumerate(brief.get("claims") or []):
            if not c.get("invalidation_conditions"):
                out.append(VerifierIssue(
                    code="claim.no_invalidation",
                    message="claim has no invalidation_conditions",
                    location=f"claims[{i}]",
                ))
        return out

    schema_result = verify_schema(brief, rules=[all_claims_have_invalidation])
    if not schema_result.passed:
        for issue in schema_result.issues:
            log.warning("verifier.fail", **asdict(issue))
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from functools import partial
from typing import Any

import structlog

log = structlog.get_logger()


_SEVERITY_RANK: dict[str, int] = {
    "info": 0,
    "warning": 1,
    "error": 2,
    "critical": 3,
}


@dataclass(frozen=True)
class VerifierIssue:
    """One verifier complaint.

    ``code`` is a short stable identifier (good for filtering, metrics,
    test assertions). ``message`` is the human-readable explanation.
    ``location`` is a dotted-path / index pointer into the output where
    the issue lives (e.g. ``"claims[2].invalidation_conditions"``).
    ``severity`` defaults to ``"error"``; ``verify()`` and friends use
    severity to decide whether the overall verification passed.
    """

    code: str
    message: str
    location: str | None = None
    severity: str = "error"


@dataclass(frozen=True)
class VerificationResult:
    """Aggregate of one verify() call.

    ``passed`` is False iff a rule crashed or any issue has severity at or
    above the configured fail threshold (default ``"error"``).
    """

    passed: bool
    issues: list[VerifierIssue]


# Generic verifier shape: no-arg callable returning a list of issues. The
# caller is responsible for binding whatever data each rule needs (via
# closures, partials, or the verify_schema / verify_evidence wrappers).
Verifier = Callable[[], list[VerifierIssue]]


def _at_or_above(severity: str, threshold: str) -> bool:
    """Severity comparison. An unknown ISSUE ``severity`` ranks highest (treated as
    failing) so a typo'd issue severity can't accidentally hide a check. The
    ``threshold`` is validated upstream by :func:`verify`, so it is always known here —
    the ``get(threshold, 99)`` fallback is defensive only."""
    return _SEVERITY_RANK.get(severity, 99) >= _SEVERITY_RANK.get(threshold, 99)


def _rule_name(rule: Any) -> str:
    """The rule's function name. Never ``repr(rule)``: a partial's repr holds its bound data."""
    try:
        # type(rule), not isinstance: that reads rule.__class__, which can raise too
        while issubclass(type(rule), partial):
            rule = rule.func
        name = getattr(rule, "__qualname__", None) or getattr(rule, "__name__", None)
        if type(name) is str:
            return name
    except Exception:  # a rule's own attribute lookup can raise anything
        pass
    return type(rule).__name__


def verify(
    *,
    rules: Sequence[Verifier],
    fail_severity: str = "error",
) -> VerificationResult:
    """Run a sequence of no-arg verifier callables. Aggregate their issues.

    Each rule returns a list of issues. An empty list means the rule had
    no complaints. Exceptions from a rule are captured as a single
    ``verifier.crash`` issue (severity ``error``) so one broken rule
    doesn't silently swallow the whole verification. A crash makes
    ``passed`` False at every ``fail_severity``. The issue and the log name
    only the rule and the exception type, never the data or the exception's
    text, which may hold PII.

    Args:
        rules: The verifiers to run. Compose with closures / partials to
            bind the data each rule needs.
        fail_severity: Issues at or above this severity cause
            ``passed=False``. Default ``"error"``; pass ``"warning"`` to
            fail strict. The rank order is ``info < warning < error <
            critical``. Must be one of those four — an unknown threshold is a
            caller bug (it would make every issue rank below it and the
            verification silently pass), so it raises ``ValueError``.

    Raises:
        ValueError: if ``fail_severity`` is not a known severity. (Issue
            severities, by contrast, are NOT validated — an unknown issue
            severity safely ranks highest and fails.)
    """
    if fail_severity not in _SEVERITY_RANK:
        raise ValueError(
            f"unknown fail_severity {fail_severity!r}; expected one of {sorted(_SEVERITY_RANK)}"
        )
    issues: list[VerifierIssue] = []
    crashed = False
    for rule in rules:
        try:
            issues.extend(rule())
        except Exception as exc:
            crashed = True
            name = _rule_name(rule)
            error = type(exc).__name__  # never str(exc): it can quote the data
            issues.append(
                VerifierIssue(
                    code="verifier.crash",
                    message=f"{name} raised: {error}",
                    severity="error",
                )
            )
            log.warning("verifier.rule_crashed", rule=name, error=error)

    passed = not crashed and not any(_at_or_above(i.severity, fail_severity) for i in issues)
    return VerificationResult(passed=passed, issues=issues)


def verify_schema(
    output: dict[str, Any],
    *,
    rules: Sequence[Callable[[dict[str, Any]], list[VerifierIssue]]],
    fail_severity: str = "error",
) -> VerificationResult:
    """Convenience entry for schema-style rules: each rule takes the
    output dict and returns issues. The kernel ``verify()`` is called
    with closures that bind ``output`` to each rule.
    """
    return verify(
        rules=[partial(rule, output) for rule in rules],
        fail_severity=fail_severity,
    )


def verify_evidence(
    output: dict[str, Any],
    source: dict[str, Any],
    *,
    rules: Sequence[Callable[[dict[str, Any], dict[str, Any]], list[VerifierIssue]]],
    fail_severity: str = "error",
) -> VerificationResult:
    """Convenience entry for evidence-style rules: each rule takes
    ``(output, source)`` and returns issues for citations that don't
    resolve, mischaracterized values, etc. The kernel ``verify()`` is
    called with closures that bind both args to each rule.
    """
    return verify(
        rules=[partial(rule, output, source) for rule in rules],
        fail_severity=fail_severity,
    )
