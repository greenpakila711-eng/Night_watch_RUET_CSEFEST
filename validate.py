"""Hand-written request validation.

The checks deliberately follow Problem Statement section 8.4 and the build
plan's ordering.  No Pydantic coercion is involved: JSON integers stay
integers, booleans never become numbers, and missing/null stays distinct from
a wrong type.
"""

from __future__ import annotations

from typing import Any

from common import (
    HttpError,
    is_int,
    parse_date,
    parse_ts,
)

EVENT_TYPES = frozenset(
    {
        "ANALYST_VERDICT",
        "BENEFICIARY_ADD",
        "BILL_PAY",
        "CARD_TXN",
        "DEVICE_CHANGE",
        "LOGIN",
        "MFS_CASHOUT",
        "PASSWORD_RESET",
        "REMITTANCE_IN",
        "RULES_UPDATE",
        "SALARY_CREDIT",
        "SESSION_END",
        "SESSION_START",
        "SIM_SWAP",
        "TRANSFER",
    }
)

MONEY_OUT = frozenset({"TRANSFER", "MFS_CASHOUT", "CARD_TXN", "BILL_PAY"})
MONEY_IN = frozenset({"SALARY_CREDIT", "REMITTANCE_IN"})
MONEY = MONEY_OUT | MONEY_IN

RAILS = frozenset({"NPSB", "BEFTN", "RTGS", "INTERNAL"})
ENTRY_MODES = frozenset({"ONLINE", "POS"})
VERDICTS = frozenset({"FRAUD", "LEGIT"})
SEGMENTS = frozenset(
    {"STUDENT", "SALARIED", "BUSINESS", "ELDERLY", "EXPAT_FAMILY", "GENERAL"}
)
AGE_BANDS = frozenset({"18-25", "26-35", "36-45", "46-59", "60+"})
DECISIONS = frozenset({"APPROVE", "HOLD", "DECLINE"})
FRAUD_REASONS = frozenset(
    {
        "ACCOUNT_TAKEOVER",
        "MULE_ACTIVITY",
        "SOCIAL_ENGINEERING_SCAM",
        "CARD_TESTING",
        "DORMANT_REACTIVATION",
    }
)
REASONS = FRAUD_REASONS | {"NONE"}

CUSTOMER_FIELDS = (
    "id",
    "segment",
    "age_band",
    "account_age_days",
    "last_active_days",
    "avg_monthly_out",
    "home_geo",
)
BENEFICIARY_FIELDS = ("account_id", "bank", "name")
MERCHANT_FIELDS = ("id", "category", "country")
COUNTERPARTY_FIELDS = ("account_id", "bank", "name", "first_seen")
CONFIG_FIELDS = (
    "night_start",
    "night_end",
    "hold_capacity_per_hour",
    "gap_timeout_ms",
    "accounts",
    "rules",
)


def _missing(container: dict[str, Any], field: str) -> bool:
    return field not in container or container[field] is None


def require(container: dict[str, Any], field: str) -> Any:
    if field not in container or container[field] is None:
        raise HttpError(400, "MISSING_FIELD")
    return container[field]


def require_object(container: dict[str, Any], field: str) -> dict[str, Any]:
    value = require(container, field)
    if not isinstance(value, dict):
        raise HttpError(400, "INVALID_FIELD")
    return value


def require_string(container: dict[str, Any], field: str) -> str:
    value = require(container, field)
    if not isinstance(value, str):
        raise HttpError(400, "INVALID_FIELD")
    return value


def require_bool(container: dict[str, Any], field: str) -> bool:
    value = require(container, field)
    if not isinstance(value, bool):
        raise HttpError(400, "INVALID_FIELD")
    return value


def require_int(container: dict[str, Any], field: str, *, positive: bool = False) -> int:
    value = require(container, field)
    if not is_int(value):
        raise HttpError(400, "INVALID_FIELD")
    if positive and value <= 0:
        raise HttpError(400, "INVALID_FIELD")
    return value


def require_nonnegative_int(container: dict[str, Any], field: str) -> int:
    value = require_int(container, field)
    if value < 0:
        raise HttpError(400, "INVALID_FIELD")
    return value


def require_enum(container: dict[str, Any], field: str, allowed: frozenset[str]) -> str:
    value = require_string(container, field)
    if value not in allowed:
        raise HttpError(400, "INVALID_FIELD")
    return value


def require_timestamp(container: dict[str, Any], field: str) -> str:
    value = require_string(container, field)
    if parse_ts(value) is None:
        raise HttpError(400, "INVALID_FIELD")
    return value


def _validate_customer(value: Any) -> None:
    if not isinstance(value, dict):
        raise HttpError(400, "INVALID_FIELD")
    for field in CUSTOMER_FIELDS:
        if _missing(value, field):
            raise HttpError(400, "MISSING_FIELD")
    if not isinstance(value["id"], str):
        raise HttpError(400, "INVALID_FIELD")
    segment = value["segment"]
    if not isinstance(segment, str) or segment not in SEGMENTS:
        raise HttpError(400, "INVALID_FIELD")
    age_band = value["age_band"]
    if not isinstance(age_band, str) or age_band not in AGE_BANDS:
        raise HttpError(400, "INVALID_FIELD")
    for field in ("account_age_days", "last_active_days", "avg_monthly_out"):
        if not is_int(value[field]) or value[field] < 0:
            raise HttpError(400, "INVALID_FIELD")
    if not isinstance(value["home_geo"], str):
        raise HttpError(400, "INVALID_FIELD")


def _validate_counterparty(value: Any) -> None:
    if not isinstance(value, dict):
        raise HttpError(400, "INVALID_FIELD")
    for field in COUNTERPARTY_FIELDS:
        if field not in value:
            raise HttpError(400, "MISSING_FIELD")
    if value["first_seen"] is None:
        pass
    elif not isinstance(value["first_seen"], str) or parse_date(value["first_seen"]) is None:
        raise HttpError(400, "INVALID_FIELD")
    for field in ("account_id", "bank", "name"):
        if value[field] is None:
            raise HttpError(400, "MISSING_FIELD")
        if not isinstance(value[field], str):
            raise HttpError(400, "INVALID_FIELD")


def _validate_beneficiary(value: Any) -> None:
    if not isinstance(value, dict):
        raise HttpError(400, "INVALID_FIELD")
    for field in BENEFICIARY_FIELDS:
        if _missing(value, field):
            raise HttpError(400, "MISSING_FIELD")
        if not isinstance(value[field], str):
            raise HttpError(400, "INVALID_FIELD")


def _validate_merchant(value: Any) -> None:
    if not isinstance(value, dict):
        raise HttpError(400, "INVALID_FIELD")
    for field in MERCHANT_FIELDS:
        if _missing(value, field):
            raise HttpError(400, "MISSING_FIELD")
        if not isinstance(value[field], str):
            raise HttpError(400, "INVALID_FIELD")


def _validate_ruleset(value: Any) -> None:
    if not isinstance(value, dict):
        raise HttpError(400, "INVALID_FIELD")
    for field in ("version", "default", "rules"):
        if _missing(value, field):
            raise HttpError(400, "MISSING_FIELD")
    if not isinstance(value["version"], str):
        raise HttpError(400, "INVALID_FIELD")
    if not isinstance(value["default"], dict):
        raise HttpError(400, "INVALID_FIELD")
    default = value["default"]
    for field in ("decision", "reason"):
        if _missing(default, field):
            raise HttpError(400, "MISSING_FIELD")
    if not isinstance(default["decision"], str) or default["decision"] not in DECISIONS:
        raise HttpError(400, "INVALID_FIELD")
    if not isinstance(default["reason"], str) or default["reason"] not in REASONS:
        raise HttpError(400, "INVALID_FIELD")
    if not isinstance(value["rules"], list):
        raise HttpError(400, "INVALID_FIELD")
    for rule in value["rules"]:
        if not isinstance(rule, dict):
            raise HttpError(400, "INVALID_FIELD")
        for field in ("id", "priority", "enabled", "text"):
            if _missing(rule, field):
                raise HttpError(400, "MISSING_FIELD")
        if not isinstance(rule["id"], str):
            raise HttpError(400, "INVALID_FIELD")
        if not is_int(rule["priority"]):
            raise HttpError(400, "INVALID_FIELD")
        if not isinstance(rule["enabled"], bool):
            raise HttpError(400, "INVALID_FIELD")
        if not isinstance(rule["text"], str):
            raise HttpError(400, "INVALID_FIELD")


def _validate_config(value: Any) -> None:
    if not isinstance(value, dict):
        raise HttpError(400, "INVALID_FIELD")
    for field in CONFIG_FIELDS:
        if _missing(value, field):
            raise HttpError(400, "MISSING_FIELD")
    require_timestamp(value, "night_start")
    require_timestamp(value, "night_end")
    capacity = require_int(value, "hold_capacity_per_hour")
    if capacity < 0:
        raise HttpError(400, "INVALID_FIELD")
    require_int(value, "gap_timeout_ms", positive=True)
    accounts = value["accounts"]
    if not isinstance(accounts, list):
        raise HttpError(400, "INVALID_FIELD")
    for account in accounts:
        if not isinstance(account, dict):
            raise HttpError(400, "INVALID_FIELD")
        for field in ("account_id", "customer_id", "balance"):
            if _missing(account, field):
                raise HttpError(400, "MISSING_FIELD")
        if not isinstance(account["account_id"], str):
            raise HttpError(400, "INVALID_FIELD")
        if not isinstance(account["customer_id"], str):
            raise HttpError(400, "INVALID_FIELD")
        if not is_int(account["balance"]) or account["balance"] < 0:
            raise HttpError(400, "INVALID_FIELD")
    _validate_ruleset(value["rules"])


# Required fields (besides the envelope) for every event type.
TYPE_FIELDS: dict[str, tuple[str, ...]] = {
    "ANALYST_VERDICT": ("ref_seq", "verdict"),
    "BENEFICIARY_ADD": ("customer", "beneficiary"),
    "BILL_PAY": ("customer", "account_id", "amount", "biller_category"),
    "CARD_TXN": ("customer", "account_id", "amount", "card_id", "merchant", "entry_mode"),
    "DEVICE_CHANGE": ("customer", "old_device_id", "new_device_id"),
    "LOGIN": ("customer", "device_id", "geo", "success"),
    "MFS_CASHOUT": ("customer", "account_id", "amount", "agent_id", "geo"),
    "PASSWORD_RESET": ("customer", "device_id", "method"),
    "REMITTANCE_IN": ("customer", "account_id", "amount", "source_country"),
    "RULES_UPDATE": ("rules",),
    "SALARY_CREDIT": ("customer", "account_id", "amount", "source"),
    "SESSION_END": (),
    "SESSION_START": ("config",),
    "SIM_SWAP": ("customer",),
    "TRANSFER": (
        "customer",
        "account_id",
        "amount",
        "rail",
        "device_id",
        "geo",
        "counterparty",
    ),
}


def _validate_type_fields(event: dict[str, Any], event_type: str) -> None:
    for field in TYPE_FIELDS[event_type]:
        if _missing(event, field):
            raise HttpError(400, "MISSING_FIELD")

    if "customer" in TYPE_FIELDS[event_type]:
        _validate_customer(event["customer"])
    if "beneficiary" in TYPE_FIELDS[event_type]:
        _validate_beneficiary(event["beneficiary"])
    if "counterparty" in TYPE_FIELDS[event_type]:
        _validate_counterparty(event["counterparty"])
    if "merchant" in TYPE_FIELDS[event_type]:
        _validate_merchant(event["merchant"])

    if "account_id" in TYPE_FIELDS[event_type]:
        if not isinstance(event["account_id"], str):
            raise HttpError(400, "INVALID_FIELD")
    if "amount" in TYPE_FIELDS[event_type]:
        if not is_int(event["amount"]) or event["amount"] <= 0:
            raise HttpError(400, "INVALID_FIELD")

    for field in (
        "biller_category",
        "card_id",
        "agent_id",
        "source",
        "source_country",
        "method",
        "geo",
        "device_id",
        "old_device_id",
        "new_device_id",
    ):
        if field in TYPE_FIELDS[event_type] and not isinstance(event[field], str):
            raise HttpError(400, "INVALID_FIELD")

    if "rail" in TYPE_FIELDS[event_type]:
        rail = event["rail"]
        if not isinstance(rail, str) or rail not in RAILS:
            raise HttpError(400, "INVALID_FIELD")
    if "entry_mode" in TYPE_FIELDS[event_type]:
        entry_mode = event["entry_mode"]
        if not isinstance(entry_mode, str) or entry_mode not in ENTRY_MODES:
            raise HttpError(400, "INVALID_FIELD")
    if "verdict" in TYPE_FIELDS[event_type]:
        verdict = event["verdict"]
        if not isinstance(verdict, str) or verdict not in VERDICTS:
            raise HttpError(400, "INVALID_FIELD")
    if "success" in TYPE_FIELDS[event_type] and not isinstance(event["success"], bool):
        raise HttpError(400, "INVALID_FIELD")

    if "ref_seq" in TYPE_FIELDS[event_type]:
        if not is_int(event["ref_seq"]) or event["ref_seq"] <= 0:
            raise HttpError(400, "INVALID_FIELD")

    if event_type == "RULES_UPDATE":
        _validate_ruleset(event["rules"])
    if event_type == "SESSION_START":
        _validate_config(event["config"])

    # memo is optional and may be null, but if present it is a string.  It is
    # documented only for TRANSFER and MFS_CASHOUT; on other types it is an
    # undocumented extra field and must be ignored.
    if (
        event_type in ("TRANSFER", "MFS_CASHOUT")
        and "memo" in event
        and event["memo"] is not None
        and not isinstance(event["memo"], str)
    ):
        raise HttpError(400, "INVALID_FIELD")


def validate_event(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise HttpError(400, "MALFORMED_JSON")

    for field in ("session_id", "seq", "type", "ts", "received_at"):
        if _missing(raw, field):
            raise HttpError(400, "MISSING_FIELD")

    event_type = raw["type"]
    if not isinstance(event_type, str) or event_type not in EVENT_TYPES:
        raise HttpError(400, "UNKNOWN_TYPE")

    if not isinstance(raw["session_id"], str):
        raise HttpError(400, "INVALID_FIELD")
    if not is_int(raw["seq"]) or raw["seq"] <= 0:
        raise HttpError(400, "INVALID_FIELD")
    if parse_ts(raw["ts"]) is None:
        raise HttpError(400, "INVALID_FIELD")
    if parse_ts(raw["received_at"]) is None:
        raise HttpError(400, "INVALID_FIELD")

    _validate_type_fields(raw, event_type)
    return raw


def check_accounts(event: dict[str, Any], accounts: dict[str, Any]) -> None:
    event_type = event["type"]
    if event_type in MONEY:
        if event.get("account_id") not in accounts:
            raise HttpError(400, "UNKNOWN_ACCOUNT")
    if event_type == "TRANSFER" and event.get("rail") == "INTERNAL":
        counterparty = event.get("counterparty") or {}
        if counterparty.get("account_id") not in accounts:
            raise HttpError(400, "UNKNOWN_ACCOUNT")
