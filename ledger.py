"""Accounts, holds, freezes, capacity, analyst verdicts and the money pipeline."""

from __future__ import annotations

import json
from typing import Any

from common import MISSING, dhaka_hour_key, parse_ts
from facts import MONEY_IN, MONEY_OUT, compute_facts, visible_facts
from rules import RuleResult, evaluate_rules


ACK_BODY = {
    "decision": "ACK",
    "reason_codes": ["NONE"],
    "matched_rules": [],
    "actions": [],
}


def _explanation(
    decision: str,
    reasons: list[str],
    matched: list[str],
    facts: dict[str, Any],
) -> str:
    if matched:
        head = f"{decision} by {', '.join(matched)} ({', '.join(reasons)})"
    else:
        head = f"{decision} ({', '.join(reasons)})"
    if facts:
        rendered = ", ".join(
            f"{key}={json.dumps(value, ensure_ascii=False)}"
            for key, value in facts.items()
        )
        return f"{head}; facts: {rendered}."
    return f"{head}."


def _money_body(
    decision: str,
    reasons: list[str],
    matched: list[str],
    actions: list[dict[str, Any]],
    balance_after: int,
    facts: dict[str, Any],
) -> dict[str, Any]:
    return {
        "decision": decision,
        "reason_codes": reasons,
        "matched_rules": matched,
        "actions": actions,
        "balance_after": balance_after,
        "facts": facts,
        "explanation": _explanation(decision, reasons, matched, facts),
    }


def _credit(state: Any, account_id: str | None, amount: int) -> None:
    if account_id is None:
        return
    account = state.accounts.get(account_id)
    if account is not None:
        account["balance"] += amount


def process_money(event: dict[str, Any], state: Any) -> tuple[int, dict[str, Any]]:
    event_type = event["type"]
    account_id = event["account_id"]
    amount = event["amount"]
    account = state.accounts[account_id]

    # 1. Money in is always credited, even to a frozen account.
    if event_type in MONEY_IN:
        account["balance"] += amount
        return 200, _money_body(
            "APPROVE", ["NONE"], [], [], account["balance"], {}
        )

    # 2. Frozen account.
    if account_id in state.frozen:
        return 200, _money_body(
            "DECLINE",
            ["ACCOUNT_FROZEN"],
            [],
            [],
            account["balance"],
            {},
        )

    # 3. Funds (equal is allowed).
    if account["balance"] < amount:
        return 200, _money_body(
            "DECLINE",
            ["INSUFFICIENT_FUNDS"],
            [],
            [],
            account["balance"],
            {},
        )

    # 4. Rule engine.
    ruleset = state.ruleset
    facts_values: dict[str, Any] = {}
    public: dict[str, Any] = {}
    if ruleset is not None:
        facts_values = compute_facts(event, state, ruleset)
        public = visible_facts(facts_values)
        result = evaluate_rules(event, facts_values, ruleset)
    else:
        result = RuleResult(
            decision="APPROVE",
            reason_codes=["NONE"],
            matched_rules=[],
            freeze=False,
        )

    decision = result.decision
    reasons = list(result.reason_codes)
    matched = list(result.matched_rules)
    actions: list[dict[str, Any]] = []

    # 5. Hold capacity.
    hold_key = None
    if decision == "HOLD":
        ts = parse_ts(event.get("ts"))
        hold_key = dhaka_hour_key(ts) if ts is not None else (None, None)
        used = state.hold_count.get(hold_key, 0)
        if used >= state.hold_capacity_per_hour:
            decision = "APPROVE"
            reasons = ["HOLD_CAPACITY_EXCEEDED"]
        else:
            state.hold_count[hold_key] = used + 1

    # 6. Freeze.
    if decision == "DECLINE" and result.freeze:
        actions = [{"type": "FREEZE", "account_id": account_id}]
        state.frozen.add(account_id)

    # 7. Apply and store.
    if decision == "APPROVE":
        account["balance"] -= amount
        if event_type == "TRANSFER" and event.get("rail") == "INTERNAL":
            _credit(state, event["counterparty"]["account_id"], amount)
    elif decision == "HOLD":
        account["balance"] -= amount
        internal_receiver = None
        if event_type == "TRANSFER" and event.get("rail") == "INTERNAL":
            internal_receiver = event["counterparty"]["account_id"]
        state.holds[event["seq"]] = {
            "account": account_id,
            "amount": amount,
            "internal_receiver": internal_receiver,
            "open": True,
            "ts": event.get("ts"),
        }

    body = _money_body(
        decision,
        reasons,
        matched,
        actions,
        account["balance"],
        public,
    )
    return 200, body


def _apply_verdict(event: dict[str, Any], state: Any) -> None:
    ref_seq = event["ref_seq"]
    verdict = event["verdict"]
    if ref_seq in state.applied_verdicts:
        return

    target = state.event_by_seq.get(ref_seq)
    if target is None:
        return

    marked_payee = False
    if verdict == "FRAUD" and target.get("type") == "TRANSFER":
        counterparty = target.get("counterparty") or {}
        payee = counterparty.get("account_id")
        if isinstance(payee, str):
            state.fraud_payees.add(payee)
            marked_payee = True

    hold = state.holds.get(ref_seq)
    processed = state.processed.get(ref_seq)
    stored_decision = processed.body.get("decision") if processed is not None else None

    if hold is not None and hold.get("open") and stored_decision == "HOLD":
        if verdict == "FRAUD":
            _credit(state, hold.get("account"), int(hold.get("amount", 0)))
            hold["open"] = False
        elif verdict == "LEGIT":
            # The sender's reservation was already removed from available
            # balance.  Capturing just closes it; INTERNAL additionally credits
            # the receiver now.
            _credit(state, hold.get("internal_receiver"), int(hold.get("amount", 0)))
            hold["open"] = False
        else:  # pragma: no cover - validation restricts the enum
            return
        state.applied_verdicts[ref_seq] = verdict
    elif marked_payee:
        state.applied_verdicts[ref_seq] = verdict


def process_non_money(event: dict[str, Any], state: Any) -> tuple[int, dict[str, Any]]:
    event_type = event["type"]

    if event_type == "ANALYST_VERDICT":
        _apply_verdict(event, state)
    elif event_type == "BENEFICIARY_ADD":
        customer = event.get("customer") or {}
        beneficiary = event.get("beneficiary") or {}
        customer_id = customer.get("id")
        beneficiary_id = beneficiary.get("account_id")
        ts = parse_ts(event.get("ts"))
        if isinstance(customer_id, str) and isinstance(beneficiary_id, str) and ts is not None:
            key = (customer_id, beneficiary_id)
            previous = state.beneficiary_adds.get(key)
            if previous is None or ts > previous:
                state.beneficiary_adds[key] = ts

    return 200, dict(ACK_BODY)
