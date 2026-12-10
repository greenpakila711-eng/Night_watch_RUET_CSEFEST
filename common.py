"""Shared primitives for Night Watch.

Nothing in this module imports any other project module, which keeps the
dependency graph acyclic and lets every other layer use the same strict
JSON-type helpers.
"""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from datetime import date, datetime, timezone, timedelta
from typing import Any


class MISSING:
    """Sentinel meaning "this fact has no value"."""

    __slots__ = ()

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return "MISSING"


MISSING = MISSING()  # type: ignore[assignment]


class HttpError(Exception):
    """An error that maps directly onto the published HTTP error table."""

    def __init__(self, status: int, code: str):
        super().__init__(code)
        self.status = status
        self.code = code


# ---------------------------------------------------------------------------
# Strict JSON types
# ---------------------------------------------------------------------------

def is_int(value: Any) -> bool:
    """True for real JSON integers.  Booleans are not integers."""

    return isinstance(value, int) and not isinstance(value, bool)


def is_number(value: Any) -> bool:
    """True for JSON numbers usable by numeric operators (booleans excluded)."""

    return is_int(value)


def json_type(value: Any) -> str:
    if value is MISSING or value is None:
        return "null"
    if isinstance(value, bool):
        return "bool"
    if isinstance(value, int):
        return "int"
    if isinstance(value, float):
        return "float"
    if isinstance(value, str):
        return "str"
    if isinstance(value, list):
        return "list"
    if isinstance(value, dict):
        return "dict"
    return type(value).__name__


def same_json_type(left: Any, right: Any) -> bool:
    return json_type(left) == json_type(right)


def strict_equal(left: Any, right: Any) -> bool:
    if json_type(left) != json_type(right):
        return False
    if isinstance(left, list):
        return len(left) == len(right) and all(
            strict_equal(a, b) for a, b in zip(left, right)
        )
    if isinstance(left, dict):
        return left.keys() == right.keys() and all(
            strict_equal(left[k], right[k]) for k in left
        )
    return left == right


def typed_value(value: Any) -> tuple[str, Any]:
    """Hashable key that keeps JSON values of different types distinct."""

    kind = json_type(value)
    if isinstance(value, list):
        return kind, json.dumps(value, sort_keys=True, ensure_ascii=False)
    if isinstance(value, dict):
        return kind, json.dumps(value, sort_keys=True, ensure_ascii=False)
    return kind, value


def nfc_lower(value: str) -> str:
    return unicodedata.normalize("NFC", value).lower()


# ---------------------------------------------------------------------------
# Time helpers (all input timestamps are Bangladesh time, UTC+06:00)
# ---------------------------------------------------------------------------

TS_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\+06:00$")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

DHAKA_TZ = timezone(timedelta(hours=6))


def parse_ts(value: Any) -> datetime | None:
    if not isinstance(value, str) or not TS_RE.match(value):
        return None
    try:
        return datetime.strptime(value, "%Y-%m-%dT%H:%M:%S%z").astimezone(
            DHAKA_TZ
        )
    except ValueError:
        return None


def parse_date(value: Any) -> date | None:
    if not isinstance(value, str) or not DATE_RE.match(value):
        return None
    try:
        return datetime.strptime(value, "%Y-%m-%d").date()
    except ValueError:
        return None


def whole_minutes_between(now: datetime, earlier: datetime) -> int:
    """Whole minutes, rounded down (never via float seconds)."""

    delta = now - earlier
    return (delta.days * 86400 + delta.seconds) // 60


def dhaka_hour_key(ts: datetime) -> tuple[date, int]:
    local = ts.astimezone(DHAKA_TZ)
    return local.date(), local.hour


# ---------------------------------------------------------------------------
# Payload canonicalisation (for idempotency)
# ---------------------------------------------------------------------------

ENVELOPE_FIELDS = ("session_id", "seq", "type", "ts")

# Documented top-level event fields beyond the envelope.  Undocumented fields
# are excluded from duplicate-payload comparison.
DOCUMENTED_TOP_LEVEL = frozenset(
    {
        "customer",
        "account_id",
        "amount",
        "counterparty",
        "merchant",
        "beneficiary",
        "config",
        "rules",
        "biller_category",
        "card_id",
        "entry_mode",
        "device_id",
        "geo",
        "agent_id",
        "source",
        "source_country",
        "success",
        "old_device_id",
        "new_device_id",
        "method",
        "ref_seq",
        "verdict",
        "memo",
    }
)


NESTED_FIELDS: dict[str, tuple[str, ...]] = {
    "customer": (
        "id",
        "segment",
        "age_band",
        "account_age_days",
        "last_active_days",
        "avg_monthly_out",
        "home_geo",
    ),
    "counterparty": ("account_id", "bank", "name", "first_seen"),
    "beneficiary": ("account_id", "bank", "name"),
    "merchant": ("id", "category", "country"),
    "config": (
        "night_start",
        "night_end",
        "hold_capacity_per_hour",
        "gap_timeout_ms",
        "accounts",
        "rules",
    ),
}

ACCOUNT_FIELDS = ("account_id", "customer_id", "balance")


def _filter_nested(key: str, value: Any) -> Any:
    if value is None or not isinstance(value, dict):
        return value
    if key == "config":
        out: dict[str, Any] = {}
        for field, field_value in value.items():
            if field not in NESTED_FIELDS["config"]:
                continue
            if field == "accounts" and isinstance(field_value, list):
                out[field] = [
                    {
                        k: item[k]
                        for k in ACCOUNT_FIELDS
                        if isinstance(item, dict) and k in item
                    }
                    if isinstance(item, dict)
                    else item
                    for item in field_value
                ]
            elif field == "rules":
                # Rules are opaque but must compare exactly.
                out[field] = field_value
            else:
                out[field] = field_value
        return out
    fields = NESTED_FIELDS.get(key)
    if fields is None:
        return value
    return {k: v for k, v in value.items() if k in fields}


def canonical_payload(event: dict[str, Any]) -> dict[str, Any]:
    """Canonical payload used for duplicate comparison.

    Excludes ``received_at`` (network jitter) and undocumented fields.
    """

    out: dict[str, Any] = {}
    for field in ENVELOPE_FIELDS:
        if field in event:
            out[field] = event[field]
    for field, value in event.items():
        if field in NESTED_FIELDS:
            out[field] = _filter_nested(field, value)
        elif field == "rules":
            out[field] = value
        elif field in DOCUMENTED_TOP_LEVEL:
            out[field] = value
    return out


def payload_hash(event: dict[str, Any]) -> str:
    blob = json.dumps(
        canonical_payload(event),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def deep_get(value: Any, path: tuple[str, ...]) -> Any:
    node = value
    for part in path:
        if not isinstance(node, dict) or part not in node:
            return MISSING
        node = node[part]
    return node


def json_default(value: Any) -> Any:  # pragma: no cover - defensive
    if value is MISSING:
        return None
    raise TypeError(f"not JSON serialisable: {type(value)!r}")


def json_compact(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=json_default)
