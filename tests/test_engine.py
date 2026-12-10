"""Table-driven rule-engine, fact, feature and ledger-adjacent unit tests."""

from __future__ import annotations

import json
from datetime import timedelta
from types import SimpleNamespace

from common import MISSING
from facts import BUILTIN_FACTS, EVENT_FIELDS, resolve_fact
from features import CURRENT_INCLUSIVE, FEATURES, FEATURE_NAMES, compute_feature
from rules import (
    CompiledRule,
    CompiledRuleset,
    combine_matches,
    evaluate_condition,
    evaluate_rules,
)
from tests.helpers import BASE, card, cashout, customer, login, sim_swap, transfer

# ---------------------------------------------------------------------------
# Operators
# ---------------------------------------------------------------------------


def leaf(fact, op, value=None):
    return {"fact": fact, "op": op, "value": value}


def test_eq_neq_are_json_type_strict():
    assert evaluate_condition(leaf("x", "eq", 1), {"x": 1})
    assert not evaluate_condition(leaf("x", "eq", 1), {"x": True})
    assert not evaluate_condition(leaf("x", "eq", 1), {"x": "1"})
    assert not evaluate_condition(leaf("x", "eq", "1"), {"x": 1})
    assert evaluate_condition(leaf("x", "neq", 2), {"x": 1})
    assert not evaluate_condition(leaf("x", "neq", 1), {"x": True})
    # Missing values make every ordinary operator false, including neq.
    assert not evaluate_condition(leaf("x", "neq", 2), {})
    assert not evaluate_condition(leaf("x", "neq", 2), {"x": None})


def test_numeric_operators():
    assert evaluate_condition(leaf("x", "gt", 5), {"x": 6})
    assert not evaluate_condition(leaf("x", "gt", 5), {"x": 5})
    assert evaluate_condition(leaf("x", "gte", 5), {"x": 5})
    assert evaluate_condition(leaf("x", "lt", 5), {"x": 4})
    assert evaluate_condition(leaf("x", "lte", 5), {"x": 5})
    # Booleans and strings are not numbers.
    assert not evaluate_condition(leaf("x", "gte", 1), {"x": True})
    assert not evaluate_condition(leaf("x", "gte", 1), {"x": "2"})
    # Value must be an integer.
    assert not evaluate_condition(leaf("x", "gte", 1.5), {"x": 2})


def test_in_not_in_and_empty_lists():
    assert evaluate_condition(leaf("x", "in", [1, 2]), {"x": 2})
    assert not evaluate_condition(leaf("x", "in", [1, 2]), {"x": True})
    assert evaluate_condition(leaf("x", "not_in", [1, 2]), {"x": 3})
    assert not evaluate_condition(leaf("x", "in", []), {"x": 1})
    assert evaluate_condition(leaf("x", "not_in", []), {"x": 1})
    # Missing stays false even for not_in.
    assert not evaluate_condition(leaf("x", "not_in", []), {})


def test_contains_any_case_and_unicode():
    assert evaluate_condition(leaf("memo", "contains_any", ["salary"]), {"memo": "SALARY"})
    assert evaluate_condition(
        leaf("memo", "contains_any", ["বোনাস"]), {"memo": "বোনাস"}
    )
    assert not evaluate_condition(leaf("memo", "contains_any", []), {"memo": "x"})
    assert not evaluate_condition(leaf("memo", "contains_any", ["x"]), {"memo": 1})
    # Empty-string element matches any present string.
    assert evaluate_condition(leaf("memo", "contains_any", [""]), {"memo": "x"})


def test_is_missing_and_groups():
    assert evaluate_condition(leaf("x", "is_missing"), {})
    assert evaluate_condition(leaf("x", "is_missing"), {"x": None})
    assert not evaluate_condition(leaf("x", "is_missing"), {"x": ""})
    assert evaluate_condition({"all": []}, {})
    assert not evaluate_condition({"any": []}, {})
    assert evaluate_condition({"not": {"any": []}}, {})
    assert evaluate_condition({"not": leaf("x", "eq", 1)}, {"x": 2})
    # not flips a missing leaf to true.
    assert evaluate_condition({"not": leaf("x", "eq", 1)}, {})


# ---------------------------------------------------------------------------
# Rules: priority, stop, combination
# ---------------------------------------------------------------------------


def mk_rule(
    rule_id,
    when,
    decision="APPROVE",
    reason="NONE",
    freeze=False,
    stop=False,
    priority=10,
    enabled=True,
):
    return CompiledRule(
        id=rule_id,
        priority=priority,
        enabled=enabled,
        when=when,
        decision=decision,
        reason=reason,
        freeze=freeze,
        stop=stop,
    )


def run_rules(rules, facts, default_decision="APPROVE", default_reason="NONE"):
    ruleset = CompiledRuleset(
        version="t",
        default_decision=default_decision,
        default_reason=default_reason,
        rules=rules,
        facts_read=set(),
    )
    return evaluate_rules({}, facts, ruleset)


def test_priority_and_code_point_tie_break():
    always = {"all": []}
    result = run_rules(
        [
            mk_rule("B", always, "HOLD", "MULE_ACTIVITY", priority=10),
            mk_rule("A", always, "APPROVE", "NONE", priority=10),
            mk_rule("C", always, "DECLINE", "ACCOUNT_TAKEOVER", priority=5),
        ],
        {},
    )
    assert result.matched_rules == ["C", "A", "B"]
    assert result.decision == "DECLINE"


def test_disabled_rule_is_skipped():
    result = run_rules(
        [mk_rule("A", {"all": []}, "DECLINE", "ACCOUNT_TAKEOVER", enabled=False)],
        {},
    )
    assert result.matched_rules == []
    assert result.decision == "APPROVE"


def test_stop_and_continue():
    always = {"all": []}
    stop_rule = mk_rule("S", always, "HOLD", "MULE_ACTIVITY", stop=True, priority=1)
    later = mk_rule("L", always, "DECLINE", "ACCOUNT_TAKEOVER", priority=2)
    result = run_rules([stop_rule, later], {})
    assert result.matched_rules == ["S"]
    assert result.decision == "HOLD"

    stop_rule.stop = False
    result = run_rules([stop_rule, later], {})
    assert result.matched_rules == ["S", "L"]
    assert result.decision == "DECLINE"


def test_combine_matches_severity_reasons_and_freeze():
    matched = [
        mk_rule("A", {"all": []}, "APPROVE", "NONE"),
        mk_rule("B", {"all": []}, "HOLD", "MULE_ACTIVITY"),
        mk_rule("C", {"all": []}, "DECLINE", "ACCOUNT_TAKEOVER", freeze=True),
    ]
    result = combine_matches(matched, "APPROVE", "NONE")
    assert result.decision == "DECLINE"
    assert result.reason_codes == ["MULE_ACTIVITY", "ACCOUNT_TAKEOVER"]
    assert result.matched_rules == ["A", "B", "C"]
    assert result.freeze is True


def test_default_when_nothing_matches():
    result = combine_matches([], "HOLD", "MULE_ACTIVITY")
    assert result.decision == "HOLD"
    assert result.reason_codes == ["MULE_ACTIVITY"]
    assert result.matched_rules == []
    assert result.freeze is False


# ---------------------------------------------------------------------------
# Facts
# ---------------------------------------------------------------------------


def fake_state(history=(), accounts=None, fraud_payees=None, beneficiary_adds=None):
    return SimpleNamespace(
        history=list(history),
        accounts=accounts or {},
        fraud_payees=fraud_payees or set(),
        beneficiary_adds=beneficiary_adds or {},
    )


def test_builtin_account_balance_and_hour():
    state = fake_state(accounts={"A-1": {"balance": 12345}})
    t = transfer(2)
    assert resolve_fact("account.balance", t, state) == 12345
    assert resolve_fact("account.balance", login(3), state) is MISSING
    assert resolve_fact("txn.hour", t, state) == 22
    t2 = transfer(90)
    assert resolve_fact("txn.hour", t2, state) == 23


def test_builtin_geo_is_home():
    state = fake_state()
    t = transfer(2, geo="Dhaka")
    assert resolve_fact("txn.geo_is_home", t, state) is True
    t["geo"] = "Rajshahi"
    assert resolve_fact("txn.geo_is_home", t, state) is False
    assert resolve_fact("txn.geo_is_home", login(3), state) is MISSING


def test_builtin_pct_floor_and_first_seen_days():
    state = fake_state()
    t = transfer(2, amount=5000, cust=customer(avg_monthly_out=30000))
    assert resolve_fact("txn.amount_pct_of_monthly_avg", t, state) == 16
    t["amount"] = 1
    t["customer"]["avg_monthly_out"] = 0
    assert resolve_fact("txn.amount_pct_of_monthly_avg", t, state) == 100

    t = transfer(3, counterparty={"account_id": "X", "bank": "B", "name": "N", "first_seen": "2026-12-01"})
    t["ts"] = "2026-12-10T22:00:00+06:00"
    assert resolve_fact("counterparty.first_seen_days", t, state) == 9
    t["counterparty"]["first_seen"] = None
    assert resolve_fact("counterparty.first_seen_days", t, state) is MISSING


def test_builtin_confirmed_fraud_and_is_new():
    state = fake_state(fraud_payees={"X-1"})
    t = transfer(2)
    assert resolve_fact("counterparty.confirmed_fraud", t, state) is True
    assert resolve_fact("counterparty.is_new", t, state) is True
    t["counterparty"]["first_seen"] = "2020-01-01"
    assert resolve_fact("counterparty.is_new", t, state) is False
    assert resolve_fact("counterparty.confirmed_fraud", t, state) is True


def test_builtin_mins_since_beneficiary_add():
    state = fake_state(
        beneficiary_adds={
            ("C-1", "X-1"): BASE + timedelta(minutes=1)
        }
    )
    t = transfer(6)
    assert resolve_fact("counterparty.mins_since_beneficiary_add", t, state) == 5
    assert (
        resolve_fact(
            "counterparty.mins_since_beneficiary_add",
            transfer(7),
            fake_state(),
        )
        is MISSING
    )


def test_event_fact_paths_and_null():
    event = transfer(2, memo="")
    event["customer"]["home_geo"] = None
    assert resolve_fact("event.customer.home_geo", event, fake_state()) is MISSING
    assert resolve_fact("event.memo", event, fake_state()) == ""
    assert resolve_fact("event.unknown", event, fake_state()) is MISSING
    assert resolve_fact("event.counterparty.bank", event, fake_state()) == "Other"


# ---------------------------------------------------------------------------
# Features
# ---------------------------------------------------------------------------


def test_registry_matches_keywords_json_and_has_six_inclusive():
    from pathlib import Path

    data = json.loads((Path(__file__).resolve().parent.parent / "keywords.json").read_text(encoding="utf-8"))
    assert set(data["features"]) == set(FEATURE_NAMES)
    assert set(data["builtin_facts"]) == set(BUILTIN_FACTS)
    assert set(data["event_fields"]) == set(EVENT_FIELDS)
    assert CURRENT_INCLUSIVE == {
        "f.agents_90m",
        "f.card_max_120m",
        "f.cp_senders_30m",
        "f.out_sum_30m_inc",
        "f.senders_15m",
        "f.senders_to_cp_60m",
    }


def test_window_boundary_and_outside():
    current = card(10)
    inside = card(0)  # exactly 10 minutes earlier
    outside = card(-1)  # 11 minutes earlier
    assert compute_feature(FEATURES["f.card_count_10m"], current, fake_state([inside])) == 1
    assert compute_feature(FEATURES["f.card_count_10m"], current, fake_state([outside])) == 0


def test_whole_minute_floor_and_midnight_crossing():
    swap = sim_swap(2)
    swap["ts"] = "2026-12-10T23:58:00+06:00"
    current = login(5)
    current["ts"] = "2026-12-11T00:01:59+06:00"
    value = compute_feature(FEATURES["f.mins_since_sim_swap"], current, fake_state([swap]))
    assert value == 3


def test_current_inclusive_vs_excluded():
    history = [transfer(2, account_id="A-2", counterparty={"account_id": "X-1", "bank": "B", "name": "N", "first_seen": None})]
    current = transfer(5, account_id="A-1", counterparty={"account_id": "X-1", "bank": "B", "name": "N", "first_seen": None})
    state = fake_state(history)
    assert compute_feature(FEATURES["f.payers_60m"], current, state) == 1
    assert compute_feature(FEATURES["f.senders_to_cp_60m"], current, state) == 2
    assert compute_feature(FEATURES["f.senders_15m"], current, state) == 2


def test_null_key_on_current_event_is_missing():
    state = fake_state([card(2)])
    assert compute_feature(FEATURES["f.card_30m"], transfer(5), state) is MISSING


def test_distinct_keeps_json_types_apart():
    history = [
        login(2, device_id=1),
        login(3, device_id="1"),
    ]
    assert compute_feature(FEATURES["f.devices_60m"], login(5), fake_state(history)) == 2


def test_sum_max_count_and_filters():
    history = [
        transfer(2, amount=12000, device_id="D-1"),
        transfer(3, amount=5000, device_id="D-1"),
    ]
    current = transfer(5, amount=1000, device_id="D-1")
    state = fake_state(history)
    assert compute_feature(FEATURES["f.dev_big_60m"], current, state) == 1
    assert compute_feature(FEATURES["f.out_sum_30m"], current, state) == 17000
    assert compute_feature(FEATURES["f.out_sum_30m_inc"], current, state) == 18000
    assert compute_feature(FEATURES["f.tr_max_60m"], current, state) == 12000

    small = [card(2, amount=100), card(3, amount=101)]
    current_card = card(5, amount=500)
    assert compute_feature(FEATURES["f.small_card_10m"], current_card, fake_state(small)) == 1


def test_last_field_and_out_new_sum():
    history = [
        transfer(2, amount=1000, memo="first"),
        transfer(3, amount=2000, memo="latest"),
    ]
    current = transfer(5)
    state = fake_state(history)
    assert compute_feature(FEATURES["f.last_memo"], current, state) == "latest"

    new_payees = [
        transfer(2, amount=1000, counterparty={"account_id": "X-1", "bank": "B", "name": "N", "first_seen": None}),
        transfer(3, amount=5000, counterparty={"account_id": "X-2", "bank": "B", "name": "N", "first_seen": "2020-01-01"}),
    ]
    assert compute_feature(FEATURES["f.out_new_sum_90m"], current, fake_state(new_payees)) == 1000
