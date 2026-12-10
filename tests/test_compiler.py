"""Compiler corpus: official R-1/R-2 ASTs plus phrasing variants."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

import compiler
from compiler import (
    deterministic_compile,
    normalize_ast,
    repair_outcome,
    validate_ast,
)
from common import MISSING
from facts import resolve_fact

SCENARIO = Path(__file__).resolve().parent / "scenarios" / "night_0.json"


def compile_text(text: str) -> dict:
    ast = repair_outcome(normalize_ast(deterministic_compile(text)), text)
    assert validate_ast(ast), ast
    return ast


def scenario() -> dict:
    return json.loads(SCENARIO.read_text(encoding="utf-8"))


def official_rules() -> tuple[str, str, str]:
    data = scenario()
    r1 = data["deliveries"][0]["event"]["config"]["rules"]["rules"][0]["text"]
    update_rules = data["deliveries"][4]["event"]["rules"]["rules"]
    return r1, update_rules[0]["text"], update_rules[1]["text"]


R_ATO_02 = {
    "all": [
        {"fact": "f.mins_since_sim_swap", "op": "lte", "value": 60},
        {"fact": "counterparty.is_new", "op": "eq", "value": True},
        {
            "any": [
                {"fact": "event.amount", "op": "gte", "value": 50000},
                {"fact": "f.out_count_10m", "op": "gte", "value": 1},
            ]
        },
    ]
}

R_ATO_03 = {
    "all": [
        {"fact": "f.failed_logins_45m", "op": "gte", "value": 2},
        {"fact": "f.mins_since_sim_swap", "op": "lte", "value": 60},
    ]
}


def test_r1_wording_compiles_to_official_r_ato_02():
    r1, _, _ = official_rules()
    ast = compile_text(r1)
    assert ast["when"] == R_ATO_02
    assert ast["then"] == {
        "decision": "DECLINE",
        "reason": "ACCOUNT_TAKEOVER",
        "freeze": True,
    }
    assert ast["stop"] is True


def test_r2_wording_compiles_to_official_asts():
    _, r2a, r2b = official_rules()
    assert compile_text(r2a)["when"] == R_ATO_02
    assert compile_text(r2a)["then"] == {
        "decision": "DECLINE",
        "reason": "ACCOUNT_TAKEOVER",
        "freeze": True,
    }
    assert compile_text(r2a)["stop"] is True

    assert compile_text(r2b)["when"] == R_ATO_03
    assert compile_text(r2b)["then"] == {
        "decision": "HOLD",
        "reason": "ACCOUNT_TAKEOVER",
        "freeze": False,
    }
    assert compile_text(r2b)["stop"] is False


def test_outcome_first_and_last():
    first = compile_text(
        "Decline it as card testing and freeze the account when the amount is more than 5000. "
        "Don't check any further rules."
    )
    last = compile_text(
        "If the amount is more than 5000, decline it as card testing, freeze the account, "
        "and don't check any further rules."
    )
    assert first["when"] == last["when"] == {"fact": "event.amount", "op": "gt", "value": 5000}
    assert first["then"] == last["then"] == {
        "decision": "DECLINE",
        "reason": "CARD_TESTING",
        "freeze": True,
    }
    assert first["stop"] is last["stop"] is True


def test_nested_not_covers_the_whole_group():
    ast = compile_text(
        'Hold it as mule activity when it is not the case that the memo contains any of these, '
        'ignoring case: "salary", "bonus", and the amount is at least 10000. Keep checking the rest.'
    )
    assert ast["when"] == {
        "not": {
            "all": [
                {"fact": "event.memo", "op": "contains_any", "value": ["salary", "bonus"]},
                {"fact": "event.amount", "op": "gte", "value": 10000},
            ]
        }
    }


def test_lists_groups_and_quoted_values():
    ast = compile_text(
        'Decline it as card testing when the card payment was sent by RTGS, and the merchant '
        'category is one of these: "GROCERY", "FUEL", and the customer is elderly. '
        "Don't check any further rules."
    )
    assert ast["when"] == {
        "all": [
            {"fact": "event.rail", "op": "eq", "value": "RTGS"},
            {"fact": "event.merchant.category", "op": "in", "value": ["GROCERY", "FUEL"]},
            {"fact": "event.customer.segment", "op": "eq", "value": "ELDERLY"},
        ]
    }

    bangla = compile_text('Hold it as mule activity when the memo is "বেতন". Keep checking the rest.')
    assert bangla["when"] == {"fact": "event.memo", "op": "eq", "value": "বেতন"}

    any_of = compile_text(
        "Decline it as dormant reactivation when any one of these: the account balance is less "
        "than 100, the customer was last active more than 400 days ago, or the account is 900 days old. "
        "Don't check any further rules."
    )
    assert any_of["when"] == {
        "any": [
            {"fact": "account.balance", "op": "lt", "value": 100},
            {"fact": "event.customer.last_active_days", "op": "gt", "value": 400},
            {"fact": "event.customer.account_age_days", "op": "eq", "value": 900},
        ]
    }


@pytest.mark.parametrize(
    ("text", "op"),
    [
        ("the amount is at least 5", "gte"),
        ("the amount is 5 or more", "gte"),
        ("the amount is no more than 5", "lte"),
        ("the amount is 5 or less", "lte"),
        ("the amount is more than 5", "gt"),
        ("the amount is less than 5", "lt"),
    ],
)
def test_boundary_words(text: str, op: str):
    ast = compile_text(f"If {text}, hold it as mule activity, and keep checking the rest.")
    assert ast["when"] == {"fact": "event.amount", "op": op, "value": 5}


def test_undefined_fact_is_accepted_and_missing_at_runtime():
    ast = compile_text(
        "If the risk score is more than 90, hold it as mule activity, and keep checking the rest."
    )
    assert ast["when"] == {"fact": "UNDEFINED:unknown", "op": "gt", "value": 90}
    empty_state = SimpleNamespace(history=[], accounts={}, fraud_payees=set(), beneficiary_adds={})
    assert resolve_fact("UNDEFINED:unknown", {}, empty_state) is MISSING


def test_dev_big_and_small_card_phrasings():
    big = compile_text(
        "Hold it as card testing when the number of earlier transfers or MFS cash-outs from the "
        "same device with an amount of at least 10000 in the 60 minutes before this one is 1 or more. "
        "Keep checking the rest."
    )
    assert big["when"] == {"fact": "f.dev_big_60m", "op": "gte", "value": 1}

    small = compile_text(
        "Hold it as card testing when the number of earlier card payments of the same card with an "
        "amount of at most 100 in the 10 minutes before this event is at least 2. "
        "Keep checking the rest."
    )
    assert small["when"] == {"fact": "f.small_card_10m", "op": "gte", "value": 2}


def test_one_bad_rule_does_not_fail_the_ruleset(monkeypatch):
    async def fake_compile_one(text, deadline):
        if "BAD" in text:
            raise compiler.RuleParseError("forced")
        return normalize_ast(deterministic_compile(text))

    monkeypatch.setattr(compiler, "_compile_one", fake_compile_one)

    raw = {
        "version": "V",
        "default": {"decision": "APPROVE", "reason": "NONE"},
        "rules": [
            {
                "id": "GOOD",
                "priority": 10,
                "enabled": True,
                "text": "If the amount is at least 1, hold it as mule activity, and keep checking the rest.",
            },
            {"id": "BAD", "priority": 20, "enabled": True, "text": "BAD"},
        ],
    }
    ruleset = __import__("asyncio").run(compiler.compile_ruleset(raw, None))
    assert [rule.id for rule in ruleset.rules] == ["GOOD"]


def test_empty_ruleset_is_valid():
    ruleset = __import__("asyncio").run(
        compiler.compile_ruleset(
            {"version": "E", "default": {"decision": "HOLD", "reason": "NONE"}, "rules": []},
            None,
        )
    )
    assert ruleset.rules == []
    assert ruleset.default_decision == "HOLD"
