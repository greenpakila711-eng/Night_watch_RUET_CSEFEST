"""Small builders for Night-Watch-format test events."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

DHAKA = timezone(timedelta(hours=6))
BASE = datetime(2026, 12, 10, 22, 0, 0, tzinfo=DHAKA)


def ts(seq: int) -> str:
    return (BASE + timedelta(minutes=seq)).strftime("%Y-%m-%dT%H:%M:%S+06:00")


def envelope(session_id: str, seq: int, event_type: str) -> dict:
    return {
        "session_id": session_id,
        "seq": seq,
        "type": event_type,
        "ts": ts(seq),
        "received_at": ts(seq),
    }


def customer(cid: str = "C-1", **overrides) -> dict:
    data = {
        "id": cid,
        "segment": "SALARIED",
        "age_band": "26-35",
        "account_age_days": 1000,
        "last_active_days": 1,
        "avg_monthly_out": 30000,
        "home_geo": "Dhaka",
    }
    data.update(overrides)
    return data


def ruleset(version: str = "R-1", decision: str = "APPROVE", reason: str = "NONE", rules=None) -> dict:
    return {
        "version": version,
        "default": {"decision": decision, "reason": reason},
        "rules": rules or [],
    }


def rule(rule_id: str, text: str, priority: int = 10, enabled: bool = True) -> dict:
    return {"id": rule_id, "priority": priority, "enabled": enabled, "text": text}


def start_event(
    session_id: str = "S-1",
    seq: int = 1,
    balance: int = 100000,
    accounts=None,
    rs=None,
    capacity: int = 5,
    gap: int = 100,
) -> dict:
    event = envelope(session_id, seq, "SESSION_START")
    event["config"] = {
        "night_start": ts(1),
        "night_end": ts(400),
        "hold_capacity_per_hour": capacity,
        "gap_timeout_ms": gap,
        "accounts": accounts
        or [{"account_id": "A-1", "customer_id": "C-1", "balance": balance}],
        "rules": rs or ruleset(),
    }
    return event


def transfer(
    seq: int,
    amount: int = 1000,
    session_id: str = "S-1",
    account_id: str = "A-1",
    rail: str = "NPSB",
    counterparty: dict | None = None,
    memo: str | None = None,
    cust: dict | None = None,
    device_id: str = "D-1",
    geo: str = "Dhaka",
) -> dict:
    event = envelope(session_id, seq, "TRANSFER")
    event.update(
        {
            "customer": cust or customer(),
            "account_id": account_id,
            "amount": amount,
            "rail": rail,
            "device_id": device_id,
            "geo": geo,
            "counterparty": counterparty
            or {
                "account_id": "X-1",
                "bank": "Other",
                "name": "Payee",
                "first_seen": None,
            },
        }
    )
    if memo is not None:
        event["memo"] = memo
    return event


def login(seq: int, success: bool = True, session_id: str = "S-1", cust: dict | None = None, device_id: str = "D-1", geo: str = "Dhaka") -> dict:
    event = envelope(session_id, seq, "LOGIN")
    event.update(
        {
            "customer": cust or customer(),
            "device_id": device_id,
            "geo": geo,
            "success": success,
        }
    )
    return event


def sim_swap(seq: int, session_id: str = "S-1", cust: dict | None = None) -> dict:
    event = envelope(session_id, seq, "SIM_SWAP")
    event["customer"] = cust or customer()
    return event


def salary(seq: int, amount: int = 1000, session_id: str = "S-1", cust: dict | None = None) -> dict:
    event = envelope(session_id, seq, "SALARY_CREDIT")
    event.update(
        {
            "customer": cust or customer(),
            "account_id": "A-1",
            "amount": amount,
            "source": "ACME",
        }
    )
    return event


def cashout(seq: int, amount: int = 1000, session_id: str = "S-1", agent: str = "AG-1", account_id: str = "A-1") -> dict:
    event = envelope(session_id, seq, "MFS_CASHOUT")
    event.update(
        {
            "customer": customer(),
            "account_id": account_id,
            "amount": amount,
            "agent_id": agent,
            "geo": "Dhaka",
        }
    )
    return event


def card(seq: int, amount: int = 1000, card_id: str = "CARD-1", session_id: str = "S-1") -> dict:
    event = envelope(session_id, seq, "CARD_TXN")
    event.update(
        {
            "customer": customer(),
            "account_id": "A-1",
            "amount": amount,
            "card_id": card_id,
            "merchant": {"id": "M-1", "category": "GROCERY", "country": "BD"},
            "entry_mode": "ONLINE",
        }
    )
    return event


def verdict(seq: int, ref_seq: int, verdict_value: str, session_id: str = "S-1") -> dict:
    event = envelope(session_id, seq, "ANALYST_VERDICT")
    event.update({"ref_seq": ref_seq, "verdict": verdict_value})
    return event


def end_event(seq: int, session_id: str = "S-1") -> dict:
    return envelope(session_id, seq, "SESSION_END")
