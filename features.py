"""Declarative feature registry.

Every published feature is one row in ``SPECS``.  The evaluator below is
generic; adding a feature means adding data, never a method.  ``keywords.json``
is generated from (and checked against) this registry.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from common import (
    MISSING,
    whole_minutes_between,
    is_int,
    json_type,
    parse_ts,
    typed_value,
)

MONEY_OUT = ("TRANSFER", "MFS_CASHOUT", "CARD_TXN", "BILL_PAY")
TRANSFERS = ("TRANSFER",)
LOGINS = ("LOGIN",)
CASH_OUTS = ("MFS_CASHOUT",)

# Filter names used by the generic evaluator.
F_SUCCESS_FALSE = "success_false"
F_SUCCESS_TRUE = "success_true"
F_AMOUNT_GTE_10000 = "amount_gte_10000"
F_AMOUNT_LTE_100 = "amount_lte_100"
F_FIRST_SEEN_MISSING = "first_seen_missing"


@dataclass(frozen=True)
class FeatureSpec:
    name: str
    aggregation: str
    event_types: tuple[str, ...]
    key: str | None
    window_min: int | None
    include_current: bool
    filter: str | None = None
    value_field: str | None = None
    empty_value: Any = 0


def _spec(
    name: str,
    aggregation: str,
    event_types: tuple[str, ...],
    key: str | None,
    window_min: int | None,
    include_current: bool = False,
    filter: str | None = None,
    value_field: str | None = None,
    empty_value: Any = 0,
) -> FeatureSpec:
    return FeatureSpec(
        name=name,
        aggregation=aggregation,
        event_types=event_types,
        key=key,
        window_min=window_min,
        include_current=include_current,
        filter=filter,
        value_field=value_field,
        empty_value=empty_value,
    )


SPECS: list[FeatureSpec] = [
    _spec("f.agents_90m", "distinct", CASH_OUTS, "account", 90, True, value_field="agent_id", empty_value=0),
    _spec("f.bills_20m", "count", ("BILL_PAY",), "account", 20),
    _spec("f.card_30m", "count", ("CARD_TXN",), "card", 30),
    _spec("f.card_cnt_5m", "count", ("CARD_TXN",), "card", 5),
    _spec("f.card_count_10m", "count", ("CARD_TXN",), "card", 10),
    _spec("f.card_max_120m", "max", ("CARD_TXN",), "card", 120, True, value_field="amount", empty_value=MISSING),
    _spec("f.card_max_30m", "max", ("CARD_TXN",), "card", 30, False, value_field="amount", empty_value=MISSING),
    _spec("f.card_txn_15m", "count", ("CARD_TXN",), "card", 15),
    _spec("f.cash_count_60m", "count", CASH_OUTS, "customer", 60),
    _spec("f.cash_max_45m", "max", CASH_OUTS, "account", 45, False, value_field="amount", empty_value=MISSING),
    _spec("f.cashouts_10m", "count", CASH_OUTS, "account", 10),
    _spec("f.cp_senders_30m", "distinct", TRANSFERS, "payee", 30, True, value_field="account_id", empty_value=0),
    _spec("f.cust_amt_60m", "sum", ("TRANSFER", "LOGIN"), "customer", 60, False, value_field="amount", empty_value=0),
    _spec("f.dev_big_60m", "count", ("TRANSFER", "MFS_CASHOUT"), "device", 60, False, filter=F_AMOUNT_GTE_10000),
    _spec("f.dev_fail_30m", "count", LOGINS, "device", 30, False, filter=F_SUCCESS_FALSE),
    _spec("f.dev_people_60m", "distinct", ("LOGIN", "TRANSFER"), "device", 60, False, value_field="customer.id", empty_value=0),
    _spec("f.devices_60m", "distinct", LOGINS, "customer", 60, False, value_field="device_id", empty_value=0),
    _spec("f.failed_25m", "count", LOGINS, "customer", 25, False, filter=F_SUCCESS_FALSE),
    _spec("f.last_memo", "last-field", TRANSFERS, "account", None, False, value_field="memo", empty_value=MISSING),
    _spec("f.last_out_memo", "last-field", ("TRANSFER", "MFS_CASHOUT"), "account", None, False, value_field="memo", empty_value=MISSING),
    _spec("f.last_reset_method", "last-field", ("PASSWORD_RESET",), "customer", None, False, value_field="method", empty_value=MISSING),
    _spec("f.mins_since_device_change", "minutes-since", ("DEVICE_CHANGE",), "customer", None, False, empty_value=MISSING),
    _spec("f.mins_since_fail", "minutes-since", LOGINS, "customer", None, False, filter=F_SUCCESS_FALSE, empty_value=MISSING),
    _spec("f.mins_since_login", "minutes-since", LOGINS, "customer", None, False, filter=F_SUCCESS_TRUE, empty_value=MISSING),
    _spec("f.mins_since_out", "minutes-since", MONEY_OUT, "account", None, False, empty_value=MISSING),
    _spec("f.mins_since_reset", "minutes-since", ("PASSWORD_RESET",), "customer", None, False, empty_value=MISSING),
    _spec("f.mins_since_sim_swap", "minutes-since", ("SIM_SWAP",), "customer", None, False, empty_value=MISSING),
    _spec("f.new_device", "last-field", ("DEVICE_CHANGE",), "customer", None, False, value_field="new_device_id", empty_value=MISSING),
    _spec("f.out_cnt_60m", "count", MONEY_OUT, "account", 60),
    _spec("f.out_new_sum_90m", "sum", TRANSFERS, "account", 90, False, filter=F_FIRST_SEEN_MISSING, value_field="amount", empty_value=0),
    _spec("f.out_sum_30m_inc", "sum", MONEY_OUT, "account", 30, True, value_field="amount", empty_value=0),
    _spec("f.payers_60m", "distinct", TRANSFERS, "payee", 60, False, value_field="account_id", empty_value=0),
    _spec("f.senders_15m", "distinct", TRANSFERS, "payee", 15, True, value_field="account_id", empty_value=0),
    _spec("f.senders_to_cp_60m", "distinct", TRANSFERS, "payee", 60, True, value_field="account_id", empty_value=0),
    _spec("f.small_card_10m", "count", ("CARD_TXN",), "card", 10, False, filter=F_AMOUNT_LTE_100),
    _spec("f.tr_max_60m", "max", TRANSFERS, "account", 60, False, value_field="amount", empty_value=MISSING),
]

# N expansions.
for _n in (20, 30, 45, 60):
    SPECS.append(
        _spec(f"f.failed_logins_{_n}m", "count", LOGINS, "customer", _n, False, filter=F_SUCCESS_FALSE)
    )
for _n in (10, 15, 20, 25, 30):
    SPECS.append(_spec(f"f.out_count_{_n}m", "count", MONEY_OUT, "account", _n))
for _n in (15, 30, 60, 90):
    SPECS.append(_spec(f"f.out_sum_{_n}m", "sum", MONEY_OUT, "account", _n, False, value_field="amount", empty_value=0))

FEATURES: dict[str, FeatureSpec] = {s.name: s for s in SPECS}
FEATURE_NAMES = frozenset(FEATURES)
CURRENT_INCLUSIVE = frozenset(s.name for s in SPECS if s.include_current)


def _nested(event: dict[str, Any], path: str) -> Any:
    node: Any = event
    for part in path.split("."):
        if not isinstance(node, dict) or part not in node:
            return MISSING
        node = node[part]
    return node


def _key_value(event: dict[str, Any], key: str | None) -> Any:
    if key is None:
        return None
    if key == "account":
        return event.get("account_id", MISSING)
    if key == "customer":
        return _nested(event, "customer.id")
    if key == "card":
        return event.get("card_id", MISSING)
    if key == "device":
        return event.get("device_id", MISSING)
    if key == "payee":
        return _nested(event, "counterparty.account_id")
    return MISSING


def _value(event: dict[str, Any], field: str | None) -> Any:
    if field is None:
        return MISSING
    if "." in field:
        return _nested(event, field)
    if field == "amount":
        value = event.get("amount", MISSING)
        return value if is_int(value) else MISSING
    return event.get(field, MISSING)


def _passes_filter(event: dict[str, Any], name: str | None) -> bool:
    if name is None:
        return True
    if name == F_SUCCESS_FALSE:
        return event.get("success") is False
    if name == F_SUCCESS_TRUE:
        return event.get("success") is True
    if name == F_AMOUNT_GTE_10000:
        amount = event.get("amount", MISSING)
        return is_int(amount) and amount >= 10000
    if name == F_AMOUNT_LTE_100:
        amount = event.get("amount", MISSING)
        return is_int(amount) and amount <= 100
    if name == F_FIRST_SEEN_MISSING:
        cp = event.get("counterparty")
        if not isinstance(cp, dict):
            return True
        return cp.get("first_seen") is None
    return False


def _in_window(now, earlier, window_min: int | None) -> bool:
    if window_min is None:
        return True
    if now is None or earlier is None:
        return False
    delta = now - earlier
    seconds = delta.days * 86400 + delta.seconds
    return 0 <= seconds <= window_min * 60


def _candidate_values(spec: FeatureSpec, event: dict[str, Any], now) -> tuple[list[Any], list] | None:
    """Return (raw values, timestamps) for a past/current candidate list."""

    key_value = _key_value(event, spec.key)
    if spec.key is not None and (key_value is MISSING or key_value is None):
        return None
    values: list[Any] = []
    stamps: list[Any] = []
    return values, stamps


def _collect(spec: FeatureSpec, event: dict[str, Any], state: Any):
    """Collect qualifying events, current last.  Returns None when key is absent."""

    key_value = _key_value(event, spec.key)
    if spec.key is not None and (key_value is MISSING or key_value is None):
        return None

    now = parse_ts(event.get("ts"))
    matches: list[tuple[dict[str, Any], Any]] = []

    for past in state.history:
        if past.get("type") not in spec.event_types:
            continue
        if spec.key is not None:
            past_key = _key_value(past, spec.key)
            if past_key is MISSING or past_key is None:
                continue
            if json_type(past_key) != json_type(key_value) or past_key != key_value:
                continue
        if spec.window_min is not None:
            if not _in_window(now, parse_ts(past.get("ts")), spec.window_min):
                continue
        if not _passes_filter(past, spec.filter):
            continue
        matches.append((past, parse_ts(past.get("ts"))))

    if spec.include_current and event.get("type") in spec.event_types:
        if _passes_filter(event, spec.filter):
            matches.append((event, now))

    return matches


def compute_feature(spec: FeatureSpec, event: dict[str, Any], state: Any) -> Any:
    collected = _collect(spec, event, state)
    if collected is None:
        return MISSING

    agg = spec.aggregation
    if agg == "count":
        return len(collected)
    if agg == "sum":
        total = 0
        for item, _ts in collected:
            value = _value(item, spec.value_field)
            if is_int(value):
                total += value
        return total
    if agg == "max":
        best = None
        for item, _ts in collected:
            value = _value(item, spec.value_field)
            if is_int(value) and (best is None or value > best):
                best = value
        return MISSING if best is None else best
    if agg == "distinct":
        values = set()
        for item, _ts in collected:
            value = _value(item, spec.value_field)
            if value is MISSING or value is None:
                continue
            values.add(typed_value(value))
        return len(values)
    if agg == "minutes-since":
        latest = None
        for item, ts in collected:
            if ts is not None and (latest is None or ts > latest):
                latest = ts
        now = parse_ts(event.get("ts"))
        if latest is None or now is None:
            return MISSING
        return whole_minutes_between(now, latest)
    if agg == "last-field":
        latest_item = None
        latest_ts = None
        for item, ts in collected:
            if ts is not None and (latest_ts is None or ts > latest_ts):
                latest_ts = ts
                latest_item = item
        if latest_item is None:
            return MISSING
        value = _value(latest_item, spec.value_field)
        if value is MISSING or value is None:
            return MISSING
        return value

    return MISSING
