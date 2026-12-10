"""Event-field facts, built-in facts and the fact resolver."""

from __future__ import annotations

from typing import Any

from common import (
    MISSING,
    deep_get,
    is_int,
    parse_date,
    parse_ts,
    whole_minutes_between,
)
from features import FEATURES, compute_feature

MONEY_OUT = frozenset({"TRANSFER", "MFS_CASHOUT", "CARD_TXN", "BILL_PAY"})
MONEY_IN = frozenset({"SALARY_CREDIT", "REMITTANCE_IN"})
MONEY = MONEY_OUT | MONEY_IN

BUILTIN_FACTS = (
    "account.balance",
    "txn.hour",
    "txn.geo_is_home",
    "txn.amount_pct_of_monthly_avg",
    "counterparty.is_new",
    "counterparty.first_seen_days",
    "counterparty.confirmed_fraud",
    "counterparty.mins_since_beneficiary_add",
)

EVENT_FIELDS = (
    "event.type",
    "event.amount",
    "event.account_id",
    "event.customer.id",
    "event.customer.segment",
    "event.customer.age_band",
    "event.customer.account_age_days",
    "event.customer.last_active_days",
    "event.customer.avg_monthly_out",
    "event.customer.home_geo",
    "event.geo",
    "event.device_id",
    "event.rail",
    "event.memo",
    "event.counterparty.account_id",
    "event.counterparty.bank",
    "event.counterparty.name",
    "event.counterparty.first_seen",
    "event.agent_id",
    "event.card_id",
    "event.merchant.id",
    "event.merchant.category",
    "event.merchant.country",
    "event.entry_mode",
    "event.biller_category",
    "event.source",
    "event.source_country",
    "event.success",
    "event.old_device_id",
    "event.new_device_id",
    "event.method",
    "event.beneficiary.account_id",
    "event.beneficiary.bank",
    "event.beneficiary.name",
    "event.ref_seq",
    "event.verdict",
)

VISIBLE_FACTS = frozenset(BUILTIN_FACTS) | frozenset(FEATURES)
KNOWN_FACTS = VISIBLE_FACTS | frozenset(EVENT_FIELDS)


def _is_transfer(event: dict[str, Any]) -> bool:
    return event.get("type") == "TRANSFER"


def resolve_fact(keyword: str, event: dict[str, Any], state: Any) -> Any:
    if keyword.startswith("event."):
        value = deep_get(event, tuple(keyword[6:].split(".")))
        if value is MISSING or value is None:
            return MISSING
        return value

    if keyword.startswith("f."):
        spec = FEATURES.get(keyword)
        if spec is None:
            return MISSING
        return compute_feature(spec, event, state)

    if keyword == "account.balance":
        if event.get("type") not in MONEY_OUT:
            return MISSING
        account = state.accounts.get(event.get("account_id"))
        return account["balance"] if account else MISSING

    if keyword == "txn.hour":
        if event.get("type") not in MONEY_OUT:
            return MISSING
        ts = parse_ts(event.get("ts"))
        return ts.hour if ts is not None else MISSING

    if keyword == "txn.geo_is_home":
        # Money-out events that carry a geo: TRANSFER and MFS_CASHOUT.
        if event.get("type") not in ("TRANSFER", "MFS_CASHOUT"):
            return MISSING
        geo = event.get("geo", MISSING)
        customer = event.get("customer")
        if geo is MISSING or geo is None or not isinstance(customer, dict):
            return MISSING
        home = customer.get("home_geo", MISSING)
        if home is MISSING or home is None:
            return MISSING
        return geo == home

    if keyword == "txn.amount_pct_of_monthly_avg":
        if event.get("type") not in MONEY_OUT:
            return MISSING
        amount = event.get("amount", MISSING)
        customer = event.get("customer")
        avg = customer.get("avg_monthly_out", MISSING) if isinstance(customer, dict) else MISSING
        if not is_int(amount) or not is_int(avg):
            return MISSING
        return amount * 100 // max(1, avg)

    if keyword == "counterparty.is_new":
        if not _is_transfer(event):
            return MISSING
        cp = event.get("counterparty")
        if not isinstance(cp, dict):
            return MISSING
        return cp.get("first_seen") is None

    if keyword == "counterparty.first_seen_days":
        if not _is_transfer(event):
            return MISSING
        cp = event.get("counterparty")
        if not isinstance(cp, dict):
            return MISSING
        first_seen = cp.get("first_seen")
        if first_seen is None:
            return MISSING
        first = parse_date(first_seen)
        now = parse_ts(event.get("ts"))
        if first is None or now is None:
            return MISSING
        return (now.date() - first).days

    if keyword == "counterparty.confirmed_fraud":
        if not _is_transfer(event):
            return MISSING
        cp = event.get("counterparty")
        if not isinstance(cp, dict):
            return MISSING
        payee = cp.get("account_id", MISSING)
        if payee is MISSING or payee is None:
            return MISSING
        return payee in state.fraud_payees

    if keyword == "counterparty.mins_since_beneficiary_add":
        if not _is_transfer(event):
            return MISSING
        cp = event.get("counterparty")
        customer = event.get("customer")
        if not isinstance(cp, dict) or not isinstance(customer, dict):
            return MISSING
        customer_id = customer.get("id", MISSING)
        payee = cp.get("account_id", MISSING)
        if customer_id is MISSING or payee is MISSING:
            return MISSING
        added = state.beneficiary_adds.get((customer_id, payee))
        if added is None:
            return MISSING
        now = parse_ts(event.get("ts"))
        if now is None:
            return MISSING
        return whole_minutes_between(now, added)

    return MISSING


def compute_facts(event: dict[str, Any], state: Any, ruleset: Any) -> dict[str, Any]:
    """Resolve every fact read by any enabled rule (static collection)."""

    values: dict[str, Any] = {}
    if ruleset is None:
        return values
    for keyword in sorted(ruleset.facts_read):
        values[keyword] = resolve_fact(keyword, event, state)
    return values


def visible_facts(values: dict[str, Any]) -> dict[str, Any]:
    """Facts that belong in the response body (never event.* / undefined)."""

    out: dict[str, Any] = {}
    for keyword, value in values.items():
        if keyword not in VISIBLE_FACTS:
            continue
        out[keyword] = None if value is MISSING else value
    return out
