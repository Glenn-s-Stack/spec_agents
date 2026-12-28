"""A crashed verifier rule is named by its function, never by its data, and always fails.

All values are invented (QX markers, 000-00-0000).
"""

from __future__ import annotations

import weakref
from collections.abc import Callable
from functools import partial
from typing import Any

import pytest
from structlog.testing import capture_logs

from spec_agents.agents.verifiers import (
    VerificationResult,
    VerifierIssue,
    verify,
    verify_evidence,
    verify_schema,
)

OUTPUT: dict[str, Any] = {"patient": "QX Invented Person", "ssn": "000-00-0000"}
SOURCE: dict[str, Any] = {"chart": "QX Source Chart"}
SECRETS = ("QX Invented Person", "000-00-0000", "QX Source Chart")
SEVERITIES = ("info", "warning", "error", "critical")


def needs_claims(output: dict[str, Any]) -> list[VerifierIssue]:
    return output["claims"]


def quotes_the_data(output: dict[str, Any]) -> list[VerifierIssue]:
    int(output["ssn"])  # ValueError's own text holds the value
    return []


def quotes_the_source(output: dict[str, Any], source: dict[str, Any]) -> list[VerifierIssue]:
    raise RuntimeError(f"{output} does not match {source}")


def broken() -> list[VerifierIssue]:
    raise RuntimeError("QX Invented Person")


class NamelessRule:
    """A callable object: no __name__, and a repr that shows its data."""

    def __init__(self, data: dict[str, Any]) -> None:
        self.data = data

    def __repr__(self) -> str:
        return f"NamelessRule({self.data})"

    def __call__(self, *args: Any) -> list[VerifierIssue]:
        raise KeyError(self.data["ssn"])

    def check(self) -> list[VerifierIssue]:
        raise KeyError(self.data["ssn"])


@pytest.mark.parametrize(
    ("run", "name", "error"),
    [
        (lambda: verify_schema(OUTPUT, rules=[needs_claims]), "needs_claims", "KeyError"),
        (lambda: verify_schema(OUTPUT, rules=[quotes_the_data]), "quotes_the_data", "ValueError"),
        (
            lambda: verify_evidence(OUTPUT, SOURCE, rules=[quotes_the_source]),
            "quotes_the_source",
            "RuntimeError",
        ),
        (lambda: verify(rules=[broken]), "broken", "RuntimeError"),
        (lambda: verify(rules=[partial(needs_claims, OUTPUT)]), "needs_claims", "KeyError"),
        (lambda: verify(rules=[NamelessRule(OUTPUT)]), "NamelessRule", "KeyError"),
        (lambda: verify_schema(OUTPUT, rules=[NamelessRule(OUTPUT)]), "NamelessRule", "KeyError"),
        (lambda: verify(rules=[NamelessRule(OUTPUT).check]), "NamelessRule.check", "KeyError"),
    ],
)
def test_crash_names_the_rule_and_exception_type_only(
    run: Callable[[], VerificationResult], name: str, error: str
) -> None:
    with capture_logs() as logs:
        result = run()

    assert result.passed is False
    assert [i.code for i in result.issues] == ["verifier.crash"]
    assert result.issues[0].message == f"{name} raised: {error}"
    assert logs == [
        {"event": "verifier.rule_crashed", "log_level": "warning", "rule": name, "error": error}
    ]
    for secret in SECRETS:
        assert secret not in repr(result)
        assert secret not in repr(logs)


class DictBackedRule:
    """Callable rule whose attributes come from a config dict (missing key: KeyError)."""

    def __init__(self, cfg: dict[str, Any]) -> None:
        self.__dict__["cfg"] = cfg

    def __getattr__(self, name: str) -> Any:
        return self.__dict__["cfg"][name]

    def __call__(self, output: dict[str, Any]) -> list[VerifierIssue]:
        return output["claims"]


def test_crash_of_dict_backed_rule_is_captured() -> None:
    kept = VerifierIssue(code="x.found", message="found")
    with capture_logs() as logs:
        result = verify_schema(OUTPUT, rules=[DictBackedRule({"limit": 1}), lambda _: [kept]])
    assert result.passed is False
    assert [i.code for i in result.issues] == ["verifier.crash", "x.found"]
    assert result.issues[0].message == "DictBackedRule raised: KeyError"
    assert [entry["rule"] for entry in logs] == ["DictBackedRule"]


def dead_proxy() -> Any:
    """A weak proxy whose rule is gone: any attribute read, even __class__, raises."""

    def gone(*args: Any) -> list[VerifierIssue]:
        return []

    return weakref.proxy(gone)


@pytest.mark.parametrize(
    "run",
    [
        lambda rule, clean: verify(rules=[rule, clean]),
        lambda rule, clean: verify_schema(OUTPUT, rules=[rule, clean]),
        lambda rule, clean: verify_evidence(OUTPUT, SOURCE, rules=[rule, clean]),
    ],
)
def test_crash_of_dead_proxy_rule_is_captured(run: Callable[..., VerificationResult]) -> None:
    kept = VerifierIssue(code="x.found", message="found")
    rule = dead_proxy()
    name = type(rule).__name__
    with capture_logs() as logs:
        result = run(rule, lambda *_: [kept])
    assert result.passed is False
    assert [i.code for i in result.issues] == ["verifier.crash", "x.found"]
    assert result.issues[0].message == f"{name} raised: ReferenceError"
    assert [entry["rule"] for entry in logs] == [name]


@pytest.mark.parametrize("threshold", SEVERITIES)
def test_crash_fails_at_every_threshold(threshold: str) -> None:
    results = [
        verify(rules=[broken, list], fail_severity=threshold),
        verify_schema(OUTPUT, rules=[needs_claims], fail_severity=threshold),
        verify_evidence(OUTPUT, SOURCE, rules=[quotes_the_source], fail_severity=threshold),
    ]
    for result in results:
        assert result.passed is False
        assert [i.code for i in result.issues] == ["verifier.crash"]


@pytest.mark.parametrize("threshold", SEVERITIES)
@pytest.mark.parametrize("severity", SEVERITIES)
def test_rules_that_do_not_crash_are_unchanged(severity: str, threshold: str) -> None:
    issue = VerifierIssue(code="x.found", message="found", severity=severity)
    with capture_logs() as logs:
        result = verify(rules=[lambda: [issue]], fail_severity=threshold)
    assert result.issues == [issue]
    assert result.passed is (SEVERITIES.index(severity) < SEVERITIES.index(threshold))
    assert logs == []
