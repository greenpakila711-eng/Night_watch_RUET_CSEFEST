"""The deterministic rule evaluator and multiple-match combination."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from common import (
    MISSING,
    is_int,
    is_number,
    nfc_lower,
    same_json_type,
    strict_equal,
)

OPERATORS = frozenset(
    {"eq", "neq", "gt", "gte", "lt", "lte", "in", "not_in", "contains_any", "is_missing"}
)

SEVERITY = {"APPROVE": 0, "HOLD": 1, "DECLINE": 2}


@dataclass
class CompiledRule:
    id: str
    priority: int
    enabled: bool
    when: dict[str, Any]
    decision: str
    reason: str
    freeze: bool
    stop: bool
    text: str = ""


@dataclass
class CompiledRuleset:
    version: str
    default_decision: str
    default_reason: str
    rules: list[CompiledRule] = field(default_factory=list)
    facts_read: set[str] = field(default_factory=set)

    def enabled_rules(self) -> list[CompiledRule]:
        return sorted(
            (r for r in self.rules if r.enabled),
            key=lambda r: (r.priority, r.id),
        )


@dataclass
class RuleResult:
    decision: str
    reason_codes: list[str]
    matched_rules: list[str]
    freeze: bool = False


def _truthy_leaf(condition: dict[str, Any], facts: dict[str, Any]) -> bool:
    fact_name = condition.get("fact")
    op = condition.get("op")
    expected = condition.get("value")
    actual = facts.get(fact_name, MISSING) if isinstance(fact_name, str) else MISSING

    if op == "is_missing":
        return actual is MISSING or actual is None

    # Every other operator is false for missing/null facts.
    if actual is MISSING or actual is None:
        return False

    if op in ("eq", "neq"):
        if not same_json_type(actual, expected):
            return False
        equal = strict_equal(actual, expected)
        return equal if op == "eq" else not equal

    if op in ("gt", "gte", "lt", "lte"):
        if not is_number(actual) or not is_int(expected):
            return False
        if op == "gt":
            return actual > expected
        if op == "gte":
            return actual >= expected
        if op == "lt":
            return actual < expected
        return actual <= expected

    if op in ("in", "not_in"):
        if not isinstance(expected, list):
            return False
        found = any(strict_equal(actual, element) for element in expected)
        return found if op == "in" else not found

    if op == "contains_any":
        if not isinstance(actual, str) or not isinstance(expected, list):
            return False
        if not expected:
            return False
        if not all(isinstance(element, str) for element in expected):
            return False
        haystack = nfc_lower(actual)
        return any(nfc_lower(element) in haystack for element in expected)

    return False


def evaluate_condition(condition: Any, facts: dict[str, Any]) -> bool:
    if not isinstance(condition, dict):
        return False
    if "all" in condition:
        children = condition.get("all")
        if not isinstance(children, list):
            return False
        return all(evaluate_condition(child, facts) for child in children)
    if "any" in condition:
        children = condition.get("any")
        if not isinstance(children, list):
            return False
        return any(evaluate_condition(child, facts) for child in children)
    if "not" in condition:
        return not evaluate_condition(condition.get("not"), facts)
    if "fact" in condition and "op" in condition:
        return _truthy_leaf(condition, facts)
    return False


def collect_fact_names(condition: Any, out: set[str]) -> None:
    if not isinstance(condition, dict):
        return
    if "all" in condition and isinstance(condition["all"], list):
        for child in condition["all"]:
            collect_fact_names(child, out)
    elif "any" in condition and isinstance(condition["any"], list):
        for child in condition["any"]:
            collect_fact_names(child, out)
    elif "not" in condition:
        collect_fact_names(condition["not"], out)
    elif isinstance(condition.get("fact"), str):
        out.add(condition["fact"])


def combine_matches(
    matched: list[CompiledRule],
    default_decision: str,
    default_reason: str,
) -> RuleResult:
    if not matched:
        return RuleResult(
            decision=default_decision,
            reason_codes=[default_reason],
            matched_rules=[],
            freeze=False,
        )

    decision = max((rule.decision for rule in matched), key=lambda d: SEVERITY[d])
    reasons: list[str] = []
    for rule in matched:
        if rule.reason not in reasons:
            reasons.append(rule.reason)
    if len(reasons) > 1 and "NONE" in reasons:
        reasons = [reason for reason in reasons if reason != "NONE"]
    if not reasons:
        reasons = [default_reason]

    freeze = decision == "DECLINE" and any(
        rule.decision == "DECLINE" and rule.freeze for rule in matched
    )
    return RuleResult(
        decision=decision,
        reason_codes=reasons,
        matched_rules=[rule.id for rule in matched],
        freeze=freeze,
    )


def evaluate_rules(event: dict[str, Any], facts: dict[str, Any], ruleset: CompiledRuleset) -> RuleResult:
    matched: list[CompiledRule] = []
    for rule in ruleset.enabled_rules():
        if evaluate_condition(rule.when, facts):
            matched.append(rule)
            if rule.stop:
                break
    return combine_matches(matched, ruleset.default_decision, ruleset.default_reason)
