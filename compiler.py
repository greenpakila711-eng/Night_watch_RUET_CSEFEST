"""Spoken English -> validated AST.

The primary path is Gemini (one asynchronous call per rule, JSON output,
strictly validated here).  A deterministic parser is kept as a fallback so a
provider outage can never turn a usable rule into a failed request.  Runtime
decisions never call an LLM.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import time
from pathlib import Path
from typing import Any

from common import (
    MISSING,
    is_int,
    parse_date,
    parse_ts,
)
from features import FEATURES, SPECS
from facts import BUILTIN_FACTS, EVENT_FIELDS
from rules import CompiledRule, CompiledRuleset, collect_fact_names

try:  # configuration is optional for tests importing the compiler directly
    from config import (
        COMPILE_BUDGET_S,
        GEMINI_API_KEY,
        GEMINI_FALLBACK_MODEL,
        GEMINI_MODEL,
        LLM_ENABLED,
    )
except Exception:  # pragma: no cover - defensive
    COMPILE_BUDGET_S = 5.5
    GEMINI_API_KEY = ""
    GEMINI_MODEL = "gemini-3.5-flash-lite"
    GEMINI_FALLBACK_MODEL = "gemini-3.7-flash"
    LLM_ENABLED = False

logger = logging.getLogger("nightwatch.compiler")

OPERATORS = frozenset(
    {"eq", "neq", "gt", "gte", "lt", "lte", "in", "not_in", "contains_any", "is_missing"}
)
DECISIONS = frozenset({"APPROVE", "HOLD", "DECLINE"})
REASONS = frozenset(
    {
        "ACCOUNT_TAKEOVER",
        "MULE_ACTIVITY",
        "SOCIAL_ENGINEERING_SCAM",
        "CARD_TESTING",
        "DORMANT_REACTIVATION",
        "NONE",
    }
)

KEYWORDS_FILE = Path(__file__).with_name("keywords.json")


def _load_known_keywords() -> set[str]:
    try:
        data = json.loads(KEYWORDS_FILE.read_text(encoding="utf-8"))
        return (
            set(data.get("event_fields", []))
            | set(data.get("builtin_facts", []))
            | set(data.get("features", []))
        )
    except Exception:
        return set(EVENT_FIELDS) | set(BUILTIN_FACTS) | set(FEATURES)


KNOWN_KEYWORDS = _load_known_keywords()


class CompilationError(Exception):
    pass


class RuleParseError(Exception):
    pass


_CACHE: dict[str, dict[str, Any]] = {}
_CACHE_LOCK = asyncio.Lock()


# ---------------------------------------------------------------------------
# Prompt material
# ---------------------------------------------------------------------------

BUILTIN_HELP = {
    "account.balance": "available balance of event.account_id just before this event (money-out only)",
    "txn.hour": "Dhaka clock hour 0-23 of event.ts (money-out only)",
    "txn.geo_is_home": "event.geo equals event.customer.home_geo (money-out events carrying geo)",
    "txn.amount_pct_of_monthly_avg": "floor(event.amount*100/max(1,event.customer.avg_monthly_out)) (money-out only)",
    "counterparty.is_new": "TRANSFER only: counterparty.first_seen is null",
    "counterparty.first_seen_days": "TRANSFER only: Dhaka calendar days since counterparty.first_seen; missing if null",
    "counterparty.confirmed_fraud": "TRANSFER only: payee was confirmed by a FRAUD analyst verdict",
    "counterparty.mins_since_beneficiary_add": "TRANSFER only: whole minutes since this customer last added this payee as a beneficiary; missing if never",
}


def _feature_help() -> str:
    lines = []
    for spec in SPECS:
        parts = [
            f"{spec.aggregation}",
            f"events={','.join(spec.event_types)}",
            f"key={spec.key or 'none'}",
            f"window={spec.window_min if spec.window_min is not None else 'whole night'}",
            f"include_current={str(spec.include_current).lower()}",
        ]
        if spec.filter:
            parts.append(f"filter={spec.filter}")
        if spec.value_field:
            parts.append(f"value={spec.value_field}")
        parts.append(f"empty={spec.empty_value if spec.empty_value is not MISSING else 'missing'}")
        lines.append(f"- {spec.name}: " + "; ".join(parts))
    return "\n".join(lines)


def _keyword_table() -> str:
    builtins = "\n".join(f"- {name}: {BUILTIN_HELP[name]}" for name in BUILTIN_FACTS)
    features = _feature_help()
    event_fields = "\n".join(f"- {name}" for name in EVENT_FIELDS)
    return (
        "BUILT-IN FACTS\n" + builtins + "\n\n"
        "FEATURES\n" + features + "\n\n"
        "EVENT FIELD FACTS\n" + event_fields
    )


FEW_SHOTS = """
EXAMPLE 1
Text: If the customer's SIM was swapped 60 minutes ago or less, and it's a transfer to a payee they have never paid before, and on top of both of those either the amount is 50000 Taka or more or the account has already sent 1 or more outgoing payments (transfers, MFS cash-outs, card payments or bill payments) in the 10 minutes before this one, then decline it as an account takeover, freeze the account, and don't check any further rules.
Output: {"when":{"all":[{"fact":"f.mins_since_sim_swap","op":"lte","value":60},{"fact":"counterparty.is_new","op":"eq","value":true},{"any":[{"fact":"event.amount","op":"gte","value":50000},{"fact":"f.out_count_10m","op":"gte","value":1}]}]},"then":{"decision":"DECLINE","reason":"ACCOUNT_TAKEOVER","freeze":true},"stop":true}

EXAMPLE 2
Text: If the customer has failed to log in 2 or more times in the 45 minutes before this event, and their SIM was swapped 60 minutes ago or less, hold it for the analysts as an account takeover, and keep checking the rest.
Output: {"when":{"all":[{"fact":"f.failed_logins_45m","op":"gte","value":2},{"fact":"f.mins_since_sim_swap","op":"lte","value":60}]},"then":{"decision":"HOLD","reason":"ACCOUNT_TAKEOVER","freeze":false},"stop":false}

EXAMPLE 3
Text: Approve it with no fraud reason when either the merchant's country is "BD" and the card payment was online, or the memo contains any of these, ignoring case: "salary", "bonus". Keep checking the rest.
Output: {"when":{"any":[{"all":[{"fact":"event.merchant.country","op":"eq","value":"BD"},{"fact":"event.entry_mode","op":"eq","value":"ONLINE"}]},{"fact":"event.memo","op":"contains_any","value":["salary","bonus"]}]},"then":{"decision":"APPROVE","reason":"NONE","freeze":false},"stop":false}

EXAMPLE 4
Text: Decline it as dormant reactivation when the account balance is less than 100 and the customer's last active days is more than 400, and freeze the account. Don't check any further rules.
Output: {"when":{"all":[{"fact":"account.balance","op":"lt","value":100},{"fact":"event.customer.last_active_days","op":"gt","value":400}]},"then":{"decision":"DECLINE","reason":"DORMANT_REACTIVATION","freeze":true},"stop":true}
""".strip()


SYSTEM_PROMPT = """You translate one bank fraud rule from English into an exact JSON AST.
Return ONLY a JSON object of the form:
{"when": <condition>, "then": {"decision":"APPROVE|HOLD|DECLINE", "reason":<reason enum>, "freeze":<boolean>}, "stop":<boolean>}

Conditions:
- leaf: {"fact": <keyword>, "op": <operator>, "value": <value>}
- group: {"all":[condition,...]} or {"any":[condition,...]}
- negation: {"not": condition}

Operators: eq, neq, gt, gte, lt, lte, in, not_in, contains_any, is_missing.
Semantics:
- eq/neq require the same JSON type. Strings are case-sensitive and not trimmed.
- gt/gte/lt/lte require a numeric fact and an integer value.
- in/not_in use a list; an empty list means in=false, not_in=true.
- contains_any uses a list of strings, NFC-normalised and lower-cased substring matching.
- is_missing is true when the fact is missing or null.
- Missing/null facts make every operator except is_missing false (including neq and not_in).

Wording conventions:
- "X or more"/"at least X" = gte; "X or less"/"no more than X" = lte; "more than X" = gt; "less than X" = lt.
- "is not equal to"/"is something other than" = neq. "it is not the case that ..." = not over the whole group.
- "is one of"/"is none of" = in/not_in. "contains any of these, ignoring case" = contains_any.
- "is missing or null" = is_missing.
- Approve/hold/decline and the reason are always stated explicitly.
- "freeze the account" sets then.freeze true (only on DECLINE).
- "don't check any further rules" sets stop true; "keep checking the rest" sets stop false.
- Every condition stated in the text must appear, and nothing extra may be added. In particular never add an event-type guard.
- "it's a transfer to a payee they have never paid before" is exactly {"fact":"counterparty.is_new","op":"eq","value":true}.
- A rule may name something the keyword table does not define; use "UNDEFINED:<short name>" as the fact.

KEYWORD TABLE
{keywords}

FEW-SHOT EXAMPLES
{few_shots}
"""


# ---------------------------------------------------------------------------
# Gemini client
# ---------------------------------------------------------------------------

_CLIENT: Any = None


async def _get_client() -> Any:
    global _CLIENT
    if _CLIENT is None:
        import httpx

        _CLIENT = httpx.AsyncClient(timeout=httpx.Timeout(8.0, connect=3.0))
    return _CLIENT


async def warm_up() -> None:
    """Warm the HTTP connection pool; never gates /health."""

    if not LLM_ENABLED or not GEMINI_API_KEY:
        return
    try:
        client = await _get_client()
        await client.get(
            "https://generativelanguage.googleapis.com/v1beta/models",
            params={"key": GEMINI_API_KEY},
            timeout=5.0,
        )
        logger.info("gemini warm-up complete")
    except Exception as exc:  # pragma: no cover - network dependent
        logger.warning("gemini warm-up failed: %s", type(exc).__name__)


async def close_client() -> None:
    global _CLIENT
    if _CLIENT is not None:
        await _CLIENT.aclose()
        _CLIENT = None


async def _call_model(model: str, rule_text: str, timeout: float) -> dict[str, Any]:
    client = await _get_client()
    url = (
        "https://generativelanguage.googleapis.com/v1beta/models/"
        f"{model}:generateContent"
    )
    prompt = SYSTEM_PROMPT.replace("{keywords}", _keyword_table()).replace(
        "{few_shots}", FEW_SHOTS
    )
    payload = {
        "systemInstruction": {"parts": [{"text": prompt}]},
        "contents": [
            {
                "role": "user",
                "parts": [
                    {
                        "text": "Translate this rule. Return only JSON.\nRule: " + rule_text
                    }
                ],
            }
        ],
        "generationConfig": {
            "temperature": 0,
            "responseMimeType": "application/json",
        },
    }
    response = await client.post(
        url,
        params={"key": GEMINI_API_KEY},
        json=payload,
        timeout=timeout,
    )
    if response.status_code != 200:
        raise RuntimeError(f"gemini status {response.status_code}")
    data = response.json()
    candidates = data.get("candidates") or []
    if not candidates:
        raise RuntimeError("gemini returned no candidates")
    parts = candidates[0].get("content", {}).get("parts") or []
    text = "".join(part.get("text", "") for part in parts)
    if not text:
        raise RuntimeError("gemini returned empty text")
    return _parse_json_object(text)


def _parse_json_object(text: str) -> dict[str, Any]:
    cleaned = text.strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned)
        cleaned = re.sub(r"\s*```$", "", cleaned)
    try:
        value = json.loads(cleaned)
    except json.JSONDecodeError:
        start = cleaned.find("{")
        end = cleaned.rfind("}")
        if start < 0 or end <= start:
            raise
        value = json.loads(cleaned[start : end + 1])
    if not isinstance(value, dict):
        raise ValueError("not a JSON object")
    return value


# ---------------------------------------------------------------------------
# AST normalisation and hard validation
# ---------------------------------------------------------------------------

def _coerce_number(value: Any) -> Any:
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, list):
        return [_coerce_number(item) for item in value]
    return value


def _normalize_condition(condition: Any) -> Any:
    if not isinstance(condition, dict):
        return condition
    if "all" in condition or "and" in condition:
        children = condition.get("all", condition.get("and"))
        return {"all": [_normalize_condition(c) for c in children]} if isinstance(children, list) else {"all": children}
    if "any" in condition or "or" in condition:
        children = condition.get("any", condition.get("or"))
        return {"any": [_normalize_condition(c) for c in children]} if isinstance(children, list) else {"any": children}
    if "not" in condition:
        return {"not": _normalize_condition(condition["not"])}
    if "fact" in condition:
        op = condition.get("op", condition.get("operator"))
        if op is None:
            for candidate in OPERATORS:
                if candidate in condition:
                    op = candidate
                    condition = dict(condition)
                    condition["value"] = condition[candidate]
                    break
        return {
            "fact": condition.get("fact"),
            "op": op,
            "value": _coerce_number(condition.get("value")),
        }
    return condition


def normalize_ast(data: dict[str, Any]) -> dict[str, Any]:
    if isinstance(data.get("rule"), dict):
        data = data["rule"]
    when = data.get("when", data.get("condition"))
    then = data.get("then", data.get("outcome", {}))
    if not isinstance(then, dict):
        then = {}
    stop = data.get("stop", then.get("stop", False))
    return {
        "when": _normalize_condition(when),
        "then": {
            "decision": then.get("decision", data.get("decision")),
            "reason": then.get("reason", data.get("reason")),
            "freeze": bool(then.get("freeze", data.get("freeze", False))),
        },
        "stop": bool(stop),
    }


def _valid_value_for_operator(op: str, value: Any) -> bool:
    if op in ("gt", "gte", "lt", "lte"):
        return is_int(value)
    if op == "is_missing":
        return True
    if op in ("eq", "neq"):
        return isinstance(value, (bool, int, str)) and not isinstance(value, float)
    if op in ("in", "not_in"):
        return isinstance(value, list) and all(
            isinstance(v, (bool, int, str)) and not isinstance(v, float) for v in value
        )
    if op == "contains_any":
        return isinstance(value, list) and all(isinstance(v, str) for v in value)
    return False


def validate_condition(condition: Any, depth: int = 1) -> bool:
    if not isinstance(condition, dict) or depth > 5:
        return False
    if "all" in condition:
        return isinstance(condition["all"], list) and all(
            validate_condition(child, depth + 1) for child in condition["all"]
        )
    if "any" in condition:
        return isinstance(condition["any"], list) and all(
            validate_condition(child, depth + 1) for child in condition["any"]
        )
    if "not" in condition:
        return validate_condition(condition["not"], depth + 1)
    if "fact" not in condition or "op" not in condition:
        return False
    fact = condition["fact"]
    op = condition["op"]
    if not isinstance(fact, str) or op not in OPERATORS:
        return False
    # Anything the keyword table does not define counts as a missing fact at
    # runtime.  Never turn such a rule into a compilation failure: the model may
    # omit the UNDEFINED: prefix, and the specification explicitly says an
    # unknown fact name alone is not a 422.
    return _valid_value_for_operator(op, condition.get("value"))


def validate_ast(ast: dict[str, Any]) -> bool:
    when = ast.get("when")
    then = ast.get("then")
    if not isinstance(then, dict):
        return False
    if then.get("decision") not in DECISIONS:
        return False
    if then.get("reason") not in REASONS:
        return False
    freeze = then.get("freeze", False)
    if not isinstance(freeze, bool):
        return False
    if freeze and then.get("decision") != "DECLINE":
        return False
    if not isinstance(ast.get("stop"), bool):
        return False
    return validate_condition(when)


# ---------------------------------------------------------------------------
# Deterministic fallback parser
# ---------------------------------------------------------------------------

_RAIL_WORDS = {
    "npsb": "NPSB",
    "beftn": "BEFTN",
    "rtgs": "RTGS",
    "internal": "INTERNAL",
}
_ENTRY_WORDS = {"online": "ONLINE", "pos": "POS", "point of sale": "POS"}
_SEGMENT_WORDS = {
    "student": "STUDENT",
    "salaried": "SALARIED",
    "business": "BUSINESS",
    "elderly": "ELDERLY",
    "expat family": "EXPAT_FAMILY",
    "general": "GENERAL",
}
_AGE_WORDS = {
    "18-25": "18-25",
    "26-35": "26-35",
    "36-45": "36-45",
    "46-59": "46-59",
    "60+": "60+",
    "aged 60 or more": "60+",
    "60 or more": "60+",
}
_VERDICT_WORDS = {"fraud": "FRAUD", "legit": "LEGIT", "legitimate": "LEGIT"}
_EVENT_TYPE_WORDS = {
    "transfer": "TRANSFER",
    "mfs cash-out": "MFS_CASH_OUT",
    "mfs cash out": "MFS_CASH_OUT",
    "cash-out": "MFS_CASH_OUT",
    "cash out": "MFS_CASH_OUT",
    "card payment": "CARD_PAYMENT",
    "bill payment": "BILL_PAYMENT",
    "login": "LOGIN",
    "device change": "DEVICE_CHANGE",
    "sim swap": "SIM_SWAP",
    "password reset": "PASSWORD_RESET",
    "beneficiary add": "BENEFICIARY_ADD",
    "analyst verdict": "ANALYST_VERDICT",
    "salary credit": "SALARY_CREDIT",
}


_LT_WORDS = ("no more than", "not more than", "at most", "or less", "or fewer")
_GTE_WORDS = ("no less than", "not less than", "at least", "or more")
_GT_WORDS = ("more than", "greater than", "above")
_LT_WORDS_STRICT = ("less than", "below")
_NEQ_WORDS = ("not equal to", "something other than")

_OP_RE = re.compile(
    "|".join(
        rf"\b{re.escape(word)}\b"
        for word in _LT_WORDS + _GTE_WORDS + _GT_WORDS + _LT_WORDS_STRICT + _NEQ_WORDS
    )
)


def _op_from_words(low: str) -> str:
    # Pick the comparison nearest the threshold (the last one); aggregate
    # phrases often contain an earlier filter boundary such as "amount of at
    # most 100 ... is at least 2".
    matches = list(_OP_RE.finditer(low))
    if not matches:
        return "eq"
    token = matches[-1].group(0)
    if token in _NEQ_WORDS:
        return "neq"
    if token in _LT_WORDS:
        return "lte"
    if token in _GTE_WORDS:
        return "gte"
    if token in _GT_WORDS:
        return "gt"
    if token in _LT_WORDS_STRICT:
        return "lt"
    return "eq"


def _integers(low: str) -> list[int]:
    # Ignore numbers inside quoted strings and inside identifiers such as
    # A-1, X-771 or D-ff02.
    cleaned = re.sub(r'"[^"]*"', '""', low)
    return [
        int(match.group(0))
        for match in re.finditer(r"(?<![A-Za-z0-9_])-?\d+(?![A-Za-z0-9_])", cleaned)
    ]


def _window(low: str) -> int | None:
    matches = re.findall(r"(\d+)\s*minutes?", low)
    return int(matches[-1]) if matches else None


def _threshold(low: str, window: int | None) -> int | None:
    values: list[int] = []
    for match in re.finditer(r"-?\d+", low):
        value = int(match.group(0))
        if window is not None and value == window and re.match(
            r"\s*minutes?", low[match.end() :]
        ):
            continue
        values.append(value)
    # The main comparison normally comes after the window and after any
    # built-in filter constant (10000 for dev_big, 100 for small_card).
    return values[-1] if values else None


def _leaf(fact: str, op: str, value: Any = None) -> dict[str, Any]:
    return {"fact": fact, "op": op, "value": value}


def _value_after_is(text: str, low: str) -> Any:
    quoted = re.findall(r'"([^"]*)"', text)
    if quoted:
        return quoted[0]
    for phrase, value in _RAIL_WORDS.items():
        if re.search(rf"\b{re.escape(phrase)}\b", low):
            return value
    for phrase, value in _ENTRY_WORDS.items():
        if re.search(rf"\b{re.escape(phrase)}\b", low):
            return value
    for phrase, value in _SEGMENT_WORDS.items():
        if re.search(rf"\b{re.escape(phrase)}\b", low):
            return value
    for phrase, value in _AGE_WORDS.items():
        if phrase in low:
            return value
    for phrase, value in _VERDICT_WORDS.items():
        if re.search(rf"\b{re.escape(phrase)}\b", low):
            return value
    if re.search(r"\btrue\b|\byes\b", low):
        return True
    if re.search(r"\bfalse\b|\bno\b", low):
        return False
    numbers = _integers(low)
    if numbers:
        return numbers[0]
    return None


def _values_list(text: str, low: str) -> list[Any]:
    if "empty list" in low:
        return []
    quoted = re.findall(r'"([^"]*)"', text)
    if quoted:
        return quoted
    after = re.split(r"(?:one|none) of (?:these|them|values)?\s*:?\s*", text, maxsplit=1, flags=re.I)
    chunk = after[1] if len(after) > 1 else text
    parts = re.split(r",|\bor\b|\band\b", chunk)
    values = []
    for part in parts:
        part = part.strip(" .")
        if not part:
            continue
        mapped = _value_after_is(part, part.lower())
        if mapped is not None:
            values.append(mapped)
    return values


def _event_type_value(low: str) -> Any:
    for phrase, value in _EVENT_TYPE_WORDS.items():
        if re.search(rf"\b{re.escape(phrase)}\b", low):
            return value
    quoted = re.findall(r'"([^"]*)"', low)
    if quoted:
        return quoted[0]
    return None


def _identify_simple_fact(low: str) -> str | None:
    low = low.replace("’", "'").replace("'s", "")

    # Last-field / whole-night string features.
    if "last out memo" in low or (
        "memo" in low
        and "latest" in low
        and ("mfs cash-out" in low or "cash-out" in low or "transfers or mfs" in low)
    ):
        return "f.last_out_memo"
    if "last memo" in low or ("memo" in low and "latest" in low and "transfer" in low):
        return "f.last_memo"
    if "method" in low and ("password reset" in low or "reset" in low):
        return "f.last_reset_method"
    if "new device" in low and ("device change" in low or "changed" in low):
        return "f.new_device"

    # Built-in facts.
    if "geo is home" in low or "at home" in low or "from home" in low or "home city or district" in low:
        return "txn.geo_is_home"
    if "account balance" in low or "available balance" in low or "balance of the account" in low:
        return "account.balance"
    if "hour" in low:
        return "txn.hour"
    if "percentage" in low or "percent of" in low or "pct of" in low or "percentage of" in low:
        return "txn.amount_pct_of_monthly_avg"
    if "confirmed" in low and ("fraud" in low or "fraudster" in low):
        return "counterparty.confirmed_fraud"
    if "days" in low and ("first paid" in low or "first seen" in low):
        return "counterparty.first_seen_days"
    if ("first seen" in low or "first paid" in low) and (
        "payee" in low or "counterparty" in low
    ):
        return "event.counterparty.first_seen"
    if "beneficiary" in low and ("minute" in low or "added" in low):
        return "counterparty.mins_since_beneficiary_add"
    if ("payee" in low or "this transfer" in low or "it" in low) and (
        "new" in low or "never paid" in low or "not paid before" in low
    ):
        if "transfer" in low or "payee" in low:
            return "counterparty.is_new"

    # Customer profile.
    if "last active" in low:
        return "event.customer.last_active_days"
    if "account age" in low or re.search(r"account\b.{0,20}\bdays? old\b", low) or re.search(
        r"account\b.{0,20}\bopened\b.{0,20}\bdays?\b", low
    ):
        return "event.customer.account_age_days"
    if (
        "average monthly" in low
        or "monthly outgoing" in low
        or "monthly out" in low
        or "usual monthly" in low
    ):
        return "event.customer.avg_monthly_out"
    if "home geo" in low or "home city" in low or "home district" in low or "home place" in low:
        return "event.customer.home_geo"

    # Free-text and event fields.
    if "ref_seq" in low or "reference seq" in low or re.search(r"\bseq\b", low):
        return "event.ref_seq"
    if "event type" in low or "type of event" in low:
        return "event.type"
    if "memo" in low:
        return "event.memo"
    if "rail" in low or (
        "sent" in low and any(re.search(rf"\b{w}\b", low) for w in _RAIL_WORDS)
    ) or any(re.search(rf"\b{w}\b", low) for w in _RAIL_WORDS):
        return "event.rail"
    if "segment" in low or any(re.search(rf"\b{re.escape(w)}\b", low) for w in _SEGMENT_WORDS):
        return "event.customer.segment"
    if "age band" in low or "age-band" in low or (
        ("age" in low or "aged" in low) and any(p in low for p in _AGE_WORDS)
    ):
        return "event.customer.age_band"
    if "entry mode" in low or (
        ("card" in low or "payment" in low)
        and ("online" in low or "point of sale" in low or re.search(r"\bpos\b", low))
    ):
        return "event.entry_mode"
    if "merchant" in low and "category" in low:
        return "event.merchant.category"
    if "merchant" in low and "country" in low:
        return "event.merchant.country"
    if "merchant" in low and (
        " id" in f" {low}" or "the merchant is" in low or "merchant id" in low
    ):
        return "event.merchant.id"
    if "biller" in low and "category" in low:
        return "event.biller_category"
    if "source country" in low:
        return "event.source_country"
    if ("salary" in low or "credited" in low) and (
        "source" in low or "paid by" in low or "came from" in low or "from " in low
    ):
        return "event.source"
    if ("reset" in low and ("method" in low or " by " in low)) or "reset by" in low or "method of the reset" in low:
        return "event.method"
    if "verdict" in low:
        return "event.verdict"
    if "old device" in low or "device before" in low:
        return "event.old_device_id"
    if "new device" in low or "device after" in low:
        return "event.new_device_id"
    if ("agent" in low and (" id" in f" {low}" or "the agent is" in low or "agent_id" in low)) or (
        "mfs agent" in low
    ):
        return "event.agent_id"
    if "card" in low and (
        " id" in f" {low}" or "the card is" in low or "card used" in low or "card number" in low
    ):
        return "event.card_id"
    if "beneficiary" in low and "account" in low:
        return "event.beneficiary.account_id"
    if "beneficiary" in low and "bank" in low:
        return "event.beneficiary.bank"
    if "beneficiary" in low and "name" in low:
        return "event.beneficiary.name"
    if ("payee" in low or "counterparty" in low) and "account" in low:
        return "event.counterparty.account_id"
    if ("payee" in low or "counterparty" in low) and "bank" in low:
        return "event.counterparty.bank"
    if ("payee" in low or "counterparty" in low) and "name" in low:
        return "event.counterparty.name"
    if re.search(r"\baccount (?:id )?(?:is|=)\b", low) or "account id" in low:
        return "event.account_id"
    if "device" in low and "change" not in low:
        return "event.device_id"
    if (
        "customer id" in low
        or "the customer is" in low
        or ("customer" in low and "same" not in low and "different" not in low)
    ):
        return "event.customer.id"
    if "success" in low or "login worked" in low or "login succeeded" in low:
        return "event.success"
    if "geo" in low or "place" in low or "city" in low or "district" in low or "location" in low or "came from" in low or "logged in from" in low:
        return "event.geo"
    if "event type" in low or "type of event" in low:
        return "event.type"
    if "ref_seq" in low or "reference seq" in low or "the seq" in low:
        return "event.ref_seq"
    if "amount" in low:
        return "event.amount"
    return None



def _mentions_current(low: str) -> bool:
    if re.search(r"\b(?:not counting|excluding|without counting|does not count|doesn'?t count)\b", low):
        return False
    return bool(
        re.search(
            r"\b(?:including|include|counting)\s+(?:this|the current)\b|"
            r"\bthe current event also counts\b|\bthis (?:one|event|payment|transfer|card payment|cash-out) also counts\b",
            low,
        )
    )


def _identify_minutes_fact(low: str) -> str | None:
    if "sim" in low and "swap" in low:
        return "f.mins_since_sim_swap"
    if "device change" in low or "changed device" in low or "device was changed" in low:
        return "f.mins_since_device_change"
    if "log" in low and (
        "failed" in low
        or "did not work" in low
        or "didn't work" in low
        or ("success" in low and re.search(r"\bfalse\b", low))
    ):
        return "f.mins_since_fail"
    if "password reset" in low or "reset the password" in low:
        return "f.mins_since_reset"
    if "log" in low and (
        "successful" in low
        or "succeeded" in low
        or "worked" in low
        or ("success" in low and re.search(r"\btrue\b", low))
    ):
        return "f.mins_since_login"
    if "beneficiary" in low:
        return "counterparty.mins_since_beneficiary_add"
    if (
        "outgoing" in low
        or "left the account" in low
        or "money left" in low
        or ("transfer" in low and "beneficiary" not in low)
        or "cash-out" in low
        or "card payment" in low
    ):
        return "f.mins_since_out"
    return None


def _is_failed_login(low: str) -> bool:
    return "log" in low and (
        "failed" in low
        or "did not work" in low
        or "didn't work" in low
        or ("success" in low and bool(re.search(r"\bfalse\b", low)))
    )


def _identify_count_fact(low: str, window: int | None) -> str | None:
    # Device-keyed features must be checked before generic login/outgoing rows.
    if "device" in low:
        if _is_failed_login(low):
            return "f.dev_fail_30m"
        if re.search(r"different (?:customers?|people|persons?)", low) or re.search(
            r"different values? of (?:the )?customer id", low
        ):
            return "f.dev_people_60m"
        if re.search(r"different devices?", low) or re.search(
            r"different values? of (?:the )?device id", low
        ):
            return "f.devices_60m"
        if (
            "different" in low
            and "customer" in low
            and "device" not in low.split("different", 1)[1]
        ):
            return "f.devices_60m"
        if re.search(r"(?:amount|value|payment)\D{0,25}(?:at least|>=|10000)", low) or "10000" in low:
            return "f.dev_big_60m"

    if (
        "outgoing" in low
        or ("transfers" in low and "bill payments" in low)
        or ("transfers" in low and "cash-outs" in low and "card" in low)
    ):
        if window == 60:
            return "f.out_cnt_60m"
        mapping = {10: "f.out_count_10m", 15: "f.out_count_15m", 20: "f.out_count_20m", 25: "f.out_count_25m", 30: "f.out_count_30m"}
        return mapping.get(window, f"UNDEFINED:out_count_{window}m" if window else "f.out_cnt_60m")

    if "agent" in low and "different" in low:
        return "f.agents_90m"
    if "agent" in low and ("number of" in low or "how many" in low or "times" in low):
        return "f.agents_90m"
    if "bill payment" in low:
        return "f.bills_20m"
    if "card payment" in low or "card transaction" in low or "card" in low:
        if "small" in low or "at most 100" in low or "100 or less" in low:
            return "f.small_card_10m"
        mapping = {5: "f.card_cnt_5m", 10: "f.card_count_10m", 15: "f.card_txn_15m", 30: "f.card_30m"}
        return mapping.get(window or 30, "UNDEFINED:card_count")
    if "failed" in low and "log" in low:
        mapping = {20: "f.failed_logins_20m", 25: "f.failed_25m", 30: "f.failed_logins_30m", 45: "f.failed_logins_45m", 60: "f.failed_logins_60m"}
        return mapping.get(window or 45, f"UNDEFINED:failed_logins_{window}m")
    if "mfs cash-out" in low or "cash-out" in low or "cash out" in low:
        if "customer" in low:
            return "f.cash_count_60m"
        return "f.cashouts_10m"
    if (
        "different" in low
        and ("payee" in low or "sender" in low or "account" in low)
        and ("transfer" in low or "payee" in low or "sender" in low)
    ):
        if window == 15:
            return "f.senders_15m"
        if window == 30:
            return "f.cp_senders_30m"
        return "f.senders_to_cp_60m" if _mentions_current(low) else "f.payers_60m"
    return None


def _identify_sum_fact(low: str, window: int | None) -> str | None:
    if "transfer" in low and "login" in low:
        return "f.cust_amt_60m"
    if (
        "new payee" in low
        or "first_seen" in low
        or "never paid" in low
        or "had never been paid" in low
        or "not paid before" in low
    ):
        return "f.out_new_sum_90m"
    if "outgoing" in low or "transfer" in low or "cash-out" in low or "payment" in low:
        if window in (None, 30) and _mentions_current(low):
            return "f.out_sum_30m_inc"
        mapping = {15: "f.out_sum_15m", 30: "f.out_sum_30m", 60: "f.out_sum_60m", 90: "f.out_sum_90m"}
        return mapping.get(window, "f.out_sum_60m")
    return None


def _identify_max_fact(low: str) -> str | None:
    if "card" in low:
        if "120" in low or "120 minutes" in low:
            return "f.card_max_120m"
        return "f.card_max_30m"
    if "cash-out" in low or "cash out" in low:
        return "f.cash_max_45m"
    if "transfer" in low:
        return "f.tr_max_60m"
    return None


def _aggregate_leaf(low: str, clause: str) -> dict[str, Any] | None:
    """Parse a history aggregate before generic operator handling."""

    window = _window(low)

    # minutes since
    if ("minute" in low) and (
        "ago" in low or "since" in low or "passed" in low or "in the last" in low
    ):
        fact = _identify_minutes_fact(low)
        if fact is not None:
            value = window
            if value is None:
                numbers = _integers(low)
                value = numbers[0] if numbers else None
            if value is not None:
                return _leaf(fact, _op_from_words(low), value)

    # sums and maxima
    if ("sum" in low or "total" in low) and "minute" in low:
        fact = _identify_sum_fact(low, window)
        if fact:
            threshold = _threshold(low, window)
            if threshold is not None:
                return _leaf(fact, _op_from_words(low), threshold)

    if ("largest" in low or "maximum" in low or "biggest" in low or "max " in f" {low}"):
        fact = _identify_max_fact(low)
        if fact:
            threshold = _threshold(low, window)
            if threshold is not None:
                return _leaf(fact, _op_from_words(low), threshold)

    # counts / distinct values
    countish = (
        "number of" in low
        or "how many" in low
        or "times" in low
        or "different" in low
        or "outgoing" in low
        or "failed" in low
        or "agent" in low
        or "bill payment" in low
        or "card payment" in low
        or "cash-out" in low
        or "cash out" in low
        or "transfer" in low
        or "login" in low
    )
    if countish and ("minute" in low or window is not None):
        fact = _identify_count_fact(low, window)
        if fact:
            threshold = _threshold(low, window)
            if threshold is not None:
                return _leaf(fact, _op_from_words(low), threshold)

    return None



def _parse_leaf(clause: str) -> dict[str, Any]:
    clause = clause.strip(" .,")
    low = clause.lower().replace("’", "'").strip(" .,")

    # "it is not the case that <whole group>"
    match = re.match(r"(?:it is |it's )?not the case that\s+(.*)", low)
    if match:
        inner = clause[match.start(1) :]
        return {"not": _parse_condition(inner)}

    # Explicit empty-list / empty-group wording from Rule Language §1.7.
    if "empty list" in low:
        if "all of an empty list" in low:
            return {"all": []}
        if "any of an empty list" in low or "any one of an empty list" in low:
            return {"any": []}
        fact = _identify_simple_fact(low) or "UNDEFINED:empty"
        if re.search(r"\bnone of an empty list\b", low):
            return _leaf(fact, "not_in", [])
        return _leaf(fact, "in", [])

    # History aggregates.  Check before is_missing / neq because their own
    # definitions mention "first_seen is missing or null" etc.
    if "contains any" not in low:
        aggregate = _aggregate_leaf(low, clause)
        if aggregate is not None:
            return aggregate

    # contains_any
    if "contains any of these" in low or "contains any of" in low:
        fact = _identify_simple_fact(low) or "UNDEFINED:contains"
        values = _values_list(clause, low)
        return _leaf(fact, "contains_any", values)

    # is_missing
    if "missing or null" in low or re.search(r"\bis null\b", low):
        fact = _identify_simple_fact(low) or "UNDEFINED:missing"
        return _leaf(fact, "is_missing", None)

    # lists
    match = re.search(r"\bis (one|none) of\b", low)
    if match:
        fact = _identify_simple_fact(low) or "UNDEFINED:list"
        values = _values_list(clause, low)
        return _leaf(fact, "not_in" if match.group(1) == "none" else "in", values)

    # explicit inequality
    if "is not equal to" in low or "is something other than" in low:
        fact = _identify_simple_fact(low) or "UNDEFINED:neq"
        return _leaf(fact, "neq", _value_after_is(clause, low))

    # transfer to a never-paid payee
    if "transfer" in low and (
        "never paid" in low
        or "never pay" in low
        or "has not paid before" in low
        or "had never been paid" in low
    ):
        leaf = _leaf("counterparty.is_new", "eq", True)
        return {"not": leaf} if re.search(r"\bnot a transfer\b", low) else leaf

    # amount comparison (but not derived amount-style facts)
    if (
        "amount" in low
        and _integers(low)
        and not re.search(
            r"\bpercent(?:age)?\b|\bpct\b|percent of|average monthly|"
            r"monthly out|usual monthly|monthly average",
            low,
        )
    ):
        threshold = _threshold(low, None)
        if threshold is not None:
            return _leaf("event.amount", _op_from_words(low), threshold)

    # boolean / enum / string equality
    if re.search(r"\bsuccess\b", low) or re.search(
        r"\blog(?:in|ged)?\b.*\b(?:worked|succeeded|successful|failed)\b|"
        r"\b(?:worked|succeeded|successful|failed)\b.*\blog(?:in|ged)?\b",
        low,
    ):
        if "false" in low or "failed" in low or "did not work" in low or "didn't work" in low:
            return _leaf("event.success", "eq", False)
        if "true" in low or "succeeded" in low or "worked" in low or "successful" in low:
            return _leaf("event.success", "eq", True)

    fact = _identify_simple_fact(low)
    if fact:
        if fact == "event.type":
            return _leaf(fact, "eq", _event_type_value(low))
        if fact in ("txn.geo_is_home", "counterparty.confirmed_fraud"):
            return _leaf(fact, "eq", True)
        value = _value_after_is(clause, low)
        if value is not None:
            return _leaf(fact, _op_from_words(low), value)
        if "true" in low or "false" in low:
            return _leaf(fact, "eq", "true" in low)

    # A rule may deliberately mention something the keyword table does not
    # define.  It evaluates as a missing fact; it must never become a 422.
    numbers = _integers(low)
    if numbers:
        return _leaf("UNDEFINED:unknown", _op_from_words(low), numbers[0])
    quoted = re.findall(r'"([^"]*)"', clause)
    if quoted:
        return _leaf("UNDEFINED:unknown", "eq", quoted[0])
    return _leaf("UNDEFINED:unknown", "eq", True)



_LIST_MARKERS = (
    "contains any of",
    "is one of",
    "is none of",
    "one of an empty list",
    "none of an empty list",
)

_AGG_MARKERS = (
    "sum of",
    "total of",
    "number of",
    "how many",
    "largest",
    "maximum",
    "biggest",
)

_CLAUSE_START = re.compile(
    r"^(?:the|a|an|it|it's|this|that|these|those|there|their|its|his|her|"
    r"both|either|any|all|each|whether|if|when|no|not|none|customer|"
    r"amount|number|largest|maximum|sum|total)\b"
)


def _split_top_level(text: str) -> list[str]:
    chunks: list[str] = []
    start = 0
    depth = 0
    quote = False
    i = 0
    while i < len(text):
        char = text[i]
        if char == '"':
            quote = not quote
        elif not quote:
            if char in "([":
                depth += 1
            elif char in ")]":
                depth = max(0, depth - 1)
            elif depth == 0:
                current = text[start:i].lower()
                in_list = any(marker in current for marker in _LIST_MARKERS)
                in_aggregate = any(marker in current for marker in _AGG_MARKERS)
                if char == ";":
                    chunks.append(text[start:i])
                    start = i + 1
                    i += 1
                    continue
                if char == ",":
                    if not in_list and not in_aggregate:
                        chunks.append(text[start:i])
                        start = i + 1
                        i += 1
                        continue
                if text[i : i + 5].lower() == " and ":
                    rest = text[i + 5 :].lstrip()
                    rest_low = rest.lower()
                    if not in_list and not in_aggregate:
                        chunks.append(text[start:i])
                        start = i + 5
                        i += 5
                        continue
                    # Inside a spoken list or an aggregate definition, "and"
                    # usually joins values/event types.  It starts a new
                    # condition only when followed by a clear condition phrase.
                    if rest.startswith('"') or rest_low.startswith(("or ", "then ")):
                        i += 5
                        continue
                    if _CLAUSE_START.match(rest_low):
                        chunks.append(text[start:i])
                        start = i + 5
                        i += 5
                        continue
                    i += 5
                    continue
        i += 1
    chunks.append(text[start:])
    return [chunk.strip(" .,") for chunk in chunks if chunk.strip(" .,")]


def _split_either(clause: str) -> list[str]:
    low = clause.lower()
    if "either" not in low:
        return [clause]
    # Split on a top-level " or ", ignoring boundary phrases such as "or more".
    depth = 0
    quote = False
    parts: list[str] = []
    start = 0
    i = 0
    while i < len(clause):
        char = clause[i]
        if char == '"':
            quote = not quote
        elif not quote:
            if char in "([":
                depth += 1
            elif char in ")]":
                depth = max(0, depth - 1)
            elif depth == 0 and clause[i : i + 4].lower() == " or ":
                rest = clause[i + 4 :].lstrip().lower()
                if not re.match(r"(more|less|fewer|equal|higher|lower)\b", rest):
                    parts.append(clause[start:i])
                    start = i + 4
                    i += 4
                    continue
        i += 1
    parts.append(clause[start:])
    if len(parts) <= 1:
        stripped = re.sub(r"^\s*either\s+", "", clause, flags=re.I)
        return [stripped]
    first = re.sub(r"^\s*either\s+", "", parts[0], flags=re.I)
    return [first] + [part.strip() for part in parts[1:]]


def _strip_clause_prefix(clause: str) -> str:
    clause = clause.strip(" .,")
    clause = re.sub(r"^(?:and|also|then|so|but)\s+", "", clause, flags=re.I)
    clause = re.sub(r"^on top of both of those\s+", "", clause, flags=re.I)
    clause = re.sub(r"^on top of (?:both|that)\s+", "", clause, flags=re.I)
    return clause.strip(" .,")


_GROUP_START = re.compile(
    r"^(?:both|either|all of (?:these|them)|any (?:one )?of (?:these|them)|"
    r"(?:one|two|three|four|five|six|\d+)\s+things?\b|"
    r"(?:it is |it's )?not the case that)\b",
    re.I,
)


def _parse_condition(text: str, depth: int = 0) -> dict[str, Any]:
    if depth > 8:
        return _parse_leaf(text)
    text = text.strip(" .,")
    text = re.sub(r"^(?:if|when)\s+", "", text, flags=re.I)
    text = _strip_clause_prefix(text)
    if not text:
        return {"all": []}
    low = text.lower().replace("’", "'")

    # "it is not the case that ..." covers the whole following group.
    match = re.match(r"(?:it is |it's )?not the case that\s+(.*)", low)
    if match:
        return {"not": _parse_condition(text[match.start(1) :], depth + 1)}

    # Both ... and ... -> all.
    if re.match(r"^both\b", low):
        inner = re.sub(r"^both\s+", "", text, flags=re.I)
        parts = _split_top_level(inner)
        if len(parts) > 1:
            return {"all": [_parse_condition(part, depth + 1) for part in parts]}
        text = inner
        low = text.lower()

    # "all of these: ..." / "any one of these: ..." / "three things: ..."
    match = re.match(r"^all of (?:these|them)\s*:?\s*(.*)", text, flags=re.I)
    if match:
        return {
            "all": [
                _parse_condition(part, depth + 1)
                for part in _split_top_level(match.group(1))
            ]
        }
    match = re.match(r"^any (?:one )?of (?:these|them)\s*:?\s*(.*)", text, flags=re.I)
    if match:
        return {
            "any": [
                _parse_condition(part, depth + 1)
                for part in _split_top_level(match.group(1))
            ]
        }
    match = re.match(
        r"^(?:one|two|three|four|five|six|\d+)\s+things?(?:\s+come together)?\s*:\s*(.*)",
        text,
        flags=re.I,
    )
    if match:
        return {
            "all": [
                _parse_condition(part, depth + 1)
                for part in _split_top_level(match.group(1))
            ]
        }

    # Either ... or ... inside a single clause is handled per clause below.
    alternatives = _split_either(text)
    if len(alternatives) > 1 and text.lower().startswith("either"):
        return {"any": [_parse_condition(part, depth + 1) for part in alternatives]}
    if alternatives and alternatives[0] != text and text.lower().startswith("either"):
        text = alternatives[0]
        low = text.lower()

    clauses = [_strip_clause_prefix(chunk) for chunk in _split_top_level(text)]
    nodes: list[dict[str, Any]] = []
    for clause in clauses:
        if not clause:
            continue
        nested = _split_either(clause)
        if len(nested) > 1:
            nodes.append(
                {"any": [_parse_condition(part, depth + 1) for part in nested]}
            )
            continue
        if nested and nested[0] != clause:
            clause = nested[0]
        if _GROUP_START.match(clause):
            nodes.append(_parse_condition(clause, depth + 1))
            continue
        nodes.append(_parse_leaf(clause))
    if not nodes:
        return {"all": []}
    if len(nodes) == 1:
        return nodes[0]
    return {"all": nodes}




def _extract_condition_text(text: str) -> str:
    low = text.lower()

    # Outcome first: "Decline it ... when <condition>. Once that matches..."
    if re.match(r"^\s*(?:approve|hold|decline)\b", low):
        match = re.search(r"\bwhen\b", low)
        if match:
            condition = text[match.end() :]
            cut = re.search(
                r"\.\s*(?:once that matches|don'?t check|do not check|keep checking|and keep checking)",
                condition,
                flags=re.I,
            )
            if cut:
                condition = condition[: cut.start()]
            condition = re.split(
                r",?\s*then\s+(?:decline|hold|approve)\b", condition, maxsplit=1, flags=re.I
            )[0]
            return condition.strip(" .,")

    # If/when first.
    match = re.match(r"^\s*(?:if|when)\b", low)
    if match:
        start = match.end()
        rest_low = low[start:]
        outcome = re.search(
            r"(?:,\s*)?\bthen\b\s+(?:decline|hold|approve)\b", rest_low
        )
        if outcome is None:
            outcome = re.search(r",\s*(?:then\s+)?(?:decline|hold|approve)\s+it\b", rest_low)
        if outcome is None:
            outcome = re.search(r"\b(?:decline|hold|approve)\s+it\b", rest_low)
        end = start + outcome.start() if outcome else len(text)
        return text[start:end].strip(" .,")

    # Last resort: from the first "when" to the outcome/stop clause.
    match = re.search(r"\bwhen\b", low)
    if match:
        condition = text[match.end() :]
        condition = re.split(
            r",?\s*then\s+(?:decline|hold|approve)\b|\b(?:once that matches|don'?t check any further)",
            condition,
            maxsplit=1,
            flags=re.I,
        )[0]
        return condition.strip(" .,")

    return text


def _extract_decision(low: str) -> str:
    for match in re.finditer(r"\b(decline|hold|approve)\b", low):
        return {"decline": "DECLINE", "hold": "HOLD", "approve": "APPROVE"}[match.group(1)]
    return "APPROVE"


def _extract_reason(low: str) -> str:
    if "account takeover" in low:
        return "ACCOUNT_TAKEOVER"
    if "mule activity" in low:
        return "MULE_ACTIVITY"
    if "social engineering" in low:
        return "SOCIAL_ENGINEERING_SCAM"
    if "card testing" in low:
        return "CARD_TESTING"
    if "dormant reactivation" in low:
        return "DORMANT_REACTIVATION"
    return "NONE"


def deterministic_compile(text: str) -> dict[str, Any]:
    low = text.lower()
    decision = _extract_decision(low)
    reason = _extract_reason(low)
    freeze = decision == "DECLINE" and bool(re.search(r"\bfreez", low))
    stop = bool(
        re.search(
            r"(?:don'?t|do not|never)\s+(?:check|evaluate)\s+(?:any\s+)?further\s+rules",
            low,
        )
    )
    condition_text = _extract_condition_text(text)
    when = _parse_condition(condition_text)
    return {
        "when": when,
        "then": {"decision": decision, "reason": reason, "freeze": freeze},
        "stop": stop,
    }


def repair_outcome(ast: dict[str, Any], text: str) -> dict[str, Any]:
    """Trust the explicit outcome/stop words over any model mistake."""

    low = text.lower()
    decision = _extract_decision(low)
    reason = _extract_reason(low)
    freeze = decision == "DECLINE" and bool(re.search(r"\bfreez", low))
    stop = bool(
        re.search(
            r"(?:don'?t|do not|never)\s+(?:check|evaluate)\s+(?:any\s+)?further\s+rules",
            low,
        )
    )
    if "keep checking" in low:
        stop = False
    ast["then"] = {"decision": decision, "reason": reason, "freeze": freeze}
    ast["stop"] = stop
    return ast


# ---------------------------------------------------------------------------
# Rule compilation
# ---------------------------------------------------------------------------

def _cache_key(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


async def _compile_one(text: str, deadline: float) -> dict[str, Any]:
    key = _cache_key(text)
    cached = _CACHE.get(key)
    if cached is not None:
        return cached

    candidates: list[str] = []

    if LLM_ENABLED and GEMINI_API_KEY:
        models = [GEMINI_MODEL]
        if GEMINI_FALLBACK_MODEL and GEMINI_FALLBACK_MODEL != GEMINI_MODEL:
            models.append(GEMINI_FALLBACK_MODEL)
        for model in models:
            remaining = deadline - time.monotonic()
            if remaining <= 0.35:
                break
            try:
                data = await asyncio.wait_for(
                    _call_model(model, text, min(remaining, 4.0)),
                    timeout=max(0.4, remaining),
                )
                ast = repair_outcome(normalize_ast(data), text)
                if validate_ast(ast):
                    _CACHE[key] = ast
                    return ast
                logger.warning("gemini AST failed validation for rule %s", text[:60])
            except Exception as exc:
                logger.warning(
                    "gemini compile failed on %s: %s", model, type(exc).__name__
                )

    # Deterministic fallback always runs, and is the offline path.
    try:
        ast = repair_outcome(normalize_ast(deterministic_compile(text)), text)
        if validate_ast(ast):
            _CACHE[key] = ast
            return ast
        logger.warning("deterministic AST failed validation for rule %s", text[:60])
    except Exception as exc:
        logger.warning("deterministic parse failed: %s", type(exc).__name__)

    raise RuleParseError("rule could not be compiled")


async def compile_ruleset(raw: dict[str, Any], previous: CompiledRuleset | None = None) -> CompiledRuleset:
    version = raw.get("version", "")
    default = raw.get("default") or {}
    default_decision = default.get("decision", "APPROVE")
    default_reason = default.get("reason", "NONE")

    enabled = [rule for rule in raw.get("rules", []) if rule.get("enabled") is True]
    if not enabled:
        return CompiledRuleset(
            version=version,
            default_decision=default_decision,
            default_reason=default_reason,
            rules=[],
            facts_read=set(),
        )

    deadline = time.monotonic() + COMPILE_BUDGET_S
    previous_by_id = {rule.id: rule for rule in (previous.rules if previous else [])}
    semaphore = asyncio.Semaphore(6)

    async def compile_rule(rule: dict[str, Any]):
        async with semaphore:
            try:
                ast = await _compile_one(rule["text"], deadline)
                return rule, ast, None
            except Exception as exc:
                return rule, None, exc

    results = await asyncio.gather(*(compile_rule(rule) for rule in enabled))

    compiled: list[CompiledRule] = []
    for rule, ast, error in results:
        if ast is not None:
            compiled.append(
                CompiledRule(
                    id=rule["id"],
                    priority=rule.get("priority", 0),
                    enabled=True,
                    when=ast["when"],
                    decision=ast["then"]["decision"],
                    reason=ast["then"]["reason"],
                    freeze=bool(ast["then"].get("freeze", False)),
                    stop=bool(ast.get("stop", False)),
                    text=rule["text"],
                )
            )
            continue
        reused = previous_by_id.get(rule["id"])
        if reused is not None and reused.text == rule["text"]:
            compiled.append(reused)
            continue
        logger.warning("skipping uncompilable rule %s: %s", rule.get("id"), error)

    if not compiled:
        raise CompilationError("no enabled rule compiled")

    facts_read: set[str] = set()
    for rule in compiled:
        collect_fact_names(rule.when, facts_read)

    return CompiledRuleset(
        version=version,
        default_decision=default_decision,
        default_reason=default_reason,
        rules=compiled,
        facts_read=facts_read,
    )
