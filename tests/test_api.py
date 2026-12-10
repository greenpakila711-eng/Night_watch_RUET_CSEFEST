"""HTTP-level tests: validation, ledger, ordering, idempotency, isolation."""

from __future__ import annotations

import asyncio
import copy
import json

import pytest

import main
import session as session_module
from compiler import CompilationError
from tests.helpers import (
    card,
    cashout,
    customer,
    end_event,
    envelope,
    login,
    rule,
    ruleset,
    salary,
    sim_swap,
    start_event,
    transfer,
    ts,
    verdict,
)

# ---------------------------------------------------------------------------
# Small API helpers
# ---------------------------------------------------------------------------


async def start(
    client,
    *,
    sid: str = "S-1",
    balance: int = 100000,
    accounts=None,
    rs=None,
    capacity: int = 5,
    gap: int = 100,
):
    event = start_event(
        session_id=sid,
        balance=balance,
        accounts=accounts,
        rs=rs,
        capacity=capacity,
        gap=gap,
    )
    response = await client.post("/decide", json=event)
    return response


def state(sid: str = "S-1"):
    return main.manager.get(sid)


async def post(client, event):
    return await client.post("/decide", json=event)


# ---------------------------------------------------------------------------
# Health and basic money pipeline
# ---------------------------------------------------------------------------


async def test_health(client):
    response = await client.get("/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


async def test_money_in_is_always_credited(client):
    await start(client, balance=1000)
    r = await post(client, salary(2, amount=500))
    assert r.status_code == 200
    assert r.json()["decision"] == "APPROVE"
    assert r.json()["balance_after"] == 1500

    remittance = envelope("S-1", 3, "REMITTANCE_IN")
    remittance.update(
        {
            "customer": customer(),
            "account_id": "A-1",
            "amount": 200,
            "source_country": "UAE",
        }
    )
    r = await post(client, remittance)
    assert r.status_code == 200
    assert r.json()["balance_after"] == 1700


async def test_insufficient_funds_and_equal_is_allowed(client):
    await start(client, balance=500)
    r = await post(client, transfer(2, amount=600))
    assert r.status_code == 200
    assert r.json()["decision"] == "DECLINE"
    assert r.json()["reason_codes"] == ["INSUFFICIENT_FUNDS"]
    assert r.json()["matched_rules"] == []
    assert r.json()["balance_after"] == 500

    r = await post(client, transfer(3, amount=500))
    assert r.status_code == 200
    assert r.json()["decision"] == "APPROVE"
    assert r.json()["balance_after"] == 0


async def test_hold_fraud_releases_reservation(client):
    rs = ruleset(
        rules=[rule("H-1", "If the amount is at least 5000, hold it as mule activity, and keep checking the rest.")]
    )
    await start(client, balance=50000, rs=rs)
    r = await post(client, transfer(2, amount=10000))
    assert r.json()["decision"] == "HOLD"
    assert r.json()["matched_rules"] == ["H-1"]
    assert r.json()["balance_after"] == 40000

    r = await post(client, verdict(3, 2, "FRAUD"))
    assert r.status_code == 200
    assert r.json()["decision"] == "ACK"
    assert state().accounts["A-1"]["balance"] == 50000

    # A repeated verdict has no further effect.
    assert (await post(client, verdict(4, 2, "FRAUD"))).status_code == 200
    assert state().accounts["A-1"]["balance"] == 50000


async def test_internal_transfer_approve_and_legit_hold(client):
    accounts = [
        {"account_id": "A-1", "customer_id": "C-1", "balance": 50000},
        {"account_id": "A-2", "customer_id": "C-2", "balance": 0},
    ]
    await start(client, accounts=accounts)
    internal = transfer(
        2,
        amount=5000,
        rail="INTERNAL",
        counterparty={"account_id": "A-2", "bank": "Other", "name": "P", "first_seen": None},
    )
    r = await post(client, internal)
    assert r.json()["decision"] == "APPROVE"
    assert state().accounts["A-1"]["balance"] == 45000
    assert state().accounts["A-2"]["balance"] == 5000

    rs = ruleset(
        rules=[rule("H-1", "If the amount is at least 5000, hold it as mule activity, and keep checking the rest.")]
    )
    await start(client, sid="S-2", accounts=accounts, rs=rs)
    internal = transfer(
        2,
        amount=10000,
        rail="INTERNAL",
        session_id="S-2",
        counterparty={"account_id": "A-2", "bank": "Other", "name": "P", "first_seen": None},
    )
    r = await post(client, internal)
    assert r.json()["decision"] == "HOLD"
    assert state("S-2").accounts["A-1"]["balance"] == 40000
    assert state("S-2").accounts["A-2"]["balance"] == 0

    await post(client, verdict(3, 2, "LEGIT", session_id="S-2"))
    assert state("S-2").accounts["A-1"]["balance"] == 40000
    assert state("S-2").accounts["A-2"]["balance"] == 10000


async def test_freeze_blocks_money_out_but_not_money_in(client):
    rs = ruleset(
        rules=[
            rule(
                "D-1",
                "If the amount is at least 5000, decline it as account takeover, freeze the account, and don't check any further rules.",
            )
        ]
    )
    await start(client, balance=20000, rs=rs)
    r = await post(client, transfer(2, amount=6000))
    assert r.json()["decision"] == "DECLINE"
    assert r.json()["actions"] == [{"type": "FREEZE", "account_id": "A-1"}]
    assert r.json()["balance_after"] == 20000

    r = await post(client, transfer(3, amount=1000))
    assert r.json()["decision"] == "DECLINE"
    assert r.json()["reason_codes"] == ["ACCOUNT_FROZEN"]

    r = await post(client, salary(4, amount=2000))
    assert r.json()["decision"] == "APPROVE"
    assert r.json()["balance_after"] == 22000


async def test_hold_capacity_per_hour_and_verdict_does_not_restore(client):
    rs = ruleset(
        rules=[rule("H-1", "If the amount is at least 5000, hold it as mule activity, and keep checking the rest.")]
    )
    await start(client, balance=100000, rs=rs, capacity=1)

    assert (await post(client, transfer(2, amount=6000))).json()["decision"] == "HOLD"

    r = await post(client, transfer(3, amount=6000))
    assert r.json()["decision"] == "APPROVE"
    assert r.json()["reason_codes"] == ["HOLD_CAPACITY_EXCEEDED"]
    assert r.json()["matched_rules"] == ["H-1"]

    # A new Dhaka hour has its own capacity.
    r = await post(client, transfer(70, amount=6000))
    assert r.json()["decision"] == "HOLD"

    # Resolving an old hold does not give capacity back.
    await post(client, verdict(71, 2, "FRAUD"))
    r = await post(client, transfer(72, amount=6000))
    assert r.json()["decision"] == "APPROVE"
    assert r.json()["reason_codes"] == ["HOLD_CAPACITY_EXCEEDED"]


async def test_priority_combine_and_stop(client):
    rs = ruleset(
        rules=[
            rule("H", "If the amount is at least 1000, hold it as mule activity, and keep checking the rest.", priority=10),
            rule(
                "D",
                "If the amount is at least 5000, decline it as account takeover, and don't check any further rules.",
                priority=20,
            ),
            rule(
                "C",
                "If the amount is at least 1, decline it as card testing, and don't check any further rules.",
                priority=30,
            ),
        ]
    )
    await start(client, balance=20000, rs=rs)
    r = await post(client, transfer(2, amount=6000))
    body = r.json()
    assert body["decision"] == "DECLINE"
    assert body["matched_rules"] == ["H", "D"]
    assert body["reason_codes"] == ["MULE_ACTIVITY", "ACCOUNT_TAKEOVER"]


async def test_facts_are_the_static_union_of_enabled_rules(client):
    rs = ruleset(
        rules=[
            rule("A", "If the customer's SIM was swapped 60 minutes ago or less, hold it as account takeover, and keep checking the rest."),
            rule("B", "If the account balance is less than 100, decline it as dormant reactivation, and don't check any further rules."),
            rule(
                "C",
                "If the customer failed to log in 2 or more times in the 45 minutes before this event, hold it as account takeover, and keep checking the rest.",
                enabled=False,
            ),
        ]
    )
    await start(client, balance=1234, rs=rs)
    r = await post(client, transfer(2, amount=100))
    facts = r.json()["facts"]
    assert facts == {"account.balance": 1234, "f.mins_since_sim_swap": None}
    assert "event.amount" not in facts


async def test_default_hold_when_nothing_matches(client):
    rs = ruleset(decision="HOLD", reason="MULE_ACTIVITY")
    await start(client, balance=10000, rs=rs)
    r = await post(client, transfer(2, amount=1000))
    body = r.json()
    assert body["decision"] == "HOLD"
    assert body["reason_codes"] == ["MULE_ACTIVITY"]
    assert body["matched_rules"] == []
    assert body["actions"] == []


async def test_history_survives_rules_update(client):
    await start(client, gap=2000)
    await post(client, login(2, success=False))
    await post(client, login(3, success=False))

    update = envelope("S-1", 4, "RULES_UPDATE")
    update["rules"] = ruleset(
        version="R-2",
        rules=[
            rule(
                "F",
                "If the customer failed to log in 2 or more times in the 45 minutes before this event, "
                "hold it as account takeover, and keep checking the rest.",
            )
        ],
    )
    assert (await post(client, update)).status_code == 200

    r = await post(client, transfer(5, amount=100))
    body = r.json()
    assert body["decision"] == "HOLD"
    assert body["matched_rules"] == ["F"]
    assert body["facts"] == {"f.failed_logins_45m": 2}


async def test_declined_events_enter_history(client):
    rs = ruleset(
        rules=[
            rule(
                "C",
                "If the number of earlier outgoing payments of the same account in the 10 minutes "
                "before this event is 1 or more, hold it as mule activity, and keep checking the rest.",
            )
        ]
    )
    await start(client, balance=100, rs=rs)

    # Step 3 declines before the rule engine, but the event still enters history.
    r = await post(client, transfer(2, amount=1000))
    assert r.json()["decision"] == "DECLINE"
    assert r.json()["reason_codes"] == ["INSUFFICIENT_FUNDS"]

    r = await post(client, transfer(3, amount=100))
    body = r.json()
    assert body["decision"] == "HOLD"
    assert body["matched_rules"] == ["C"]
    assert body["facts"] == {"f.out_count_10m": 1}


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------


def _valid_transfer(seq=2):
    return transfer(seq)


async def test_validation_errors_do_not_consume_seq(client):
    await start(client)
    balance_before = state().accounts["A-1"]["balance"]

    def case(name, event, status, code):
        return (name, event, status, code)

    base = _valid_transfer()
    cases = []

    event = copy.deepcopy(base)
    del event["seq"]
    cases.append(case("missing envelope field", event, 400, "MISSING_FIELD"))

    event = copy.deepcopy(base)
    event["type"] = "NOT_A_TYPE"
    cases.append(case("unknown type", event, 400, "UNKNOWN_TYPE"))

    event = copy.deepcopy(base)
    event["seq"] = True
    cases.append(case("boolean seq", event, 400, "INVALID_FIELD"))

    event = copy.deepcopy(base)
    event["ts"] = "2026-12-10 22:02:00"
    cases.append(case("bad timestamp", event, 400, "INVALID_FIELD"))

    event = copy.deepcopy(base)
    del event["amount"]
    cases.append(case("missing required field", event, 400, "MISSING_FIELD"))

    for label, amount in (
        ("string amount", "100"),
        ("boolean amount", True),
        ("zero amount", 0),
        ("negative amount", -5),
        ("float amount", 100.5),
        ("whole float amount", 100.0),
    ):
        event = copy.deepcopy(base)
        event["amount"] = amount
        cases.append(case(label, event, 400, "INVALID_FIELD"))

    event = copy.deepcopy(base)
    event["rail"] = "UPI"
    cases.append(case("unknown rail", event, 400, "INVALID_FIELD"))

    event = copy.deepcopy(base)
    event["customer"]["segment"] = "RICH"
    cases.append(case("invalid segment", event, 400, "INVALID_FIELD"))

    event = copy.deepcopy(base)
    event["customer"]["age_band"] = "70+"
    cases.append(case("invalid age band", event, 400, "INVALID_FIELD"))

    event = copy.deepcopy(base)
    del event["counterparty"]["first_seen"]
    cases.append(case("missing first_seen key", event, 400, "MISSING_FIELD"))

    event = copy.deepcopy(base)
    event["counterparty"]["first_seen"] = "10-12-2026"
    cases.append(case("malformed first_seen", event, 400, "INVALID_FIELD"))

    event = copy.deepcopy(base)
    event["account_id"] = "Z-404"
    cases.append(case("unknown account", event, 400, "UNKNOWN_ACCOUNT"))

    event = copy.deepcopy(base)
    event["rail"] = "INTERNAL"
    event["counterparty"]["account_id"] = "Z-404"
    cases.append(case("unknown internal receiver", event, 400, "UNKNOWN_ACCOUNT"))

    event = copy.deepcopy(base)
    event["session_id"] = "S-404"
    cases.append(case("unknown session", event, 400, "UNKNOWN_SESSION"))

    event = login(2)
    event["success"] = "true"
    cases.append(case("non-boolean success", event, 400, "INVALID_FIELD"))

    event = verdict(2, 1, "FRAUD")
    event["verdict"] = "MAYBE"
    cases.append(case("invalid verdict", event, 400, "INVALID_FIELD"))

    for name, event, status, code in cases:
        response = await post(client, event)
        assert response.status_code == status, (name, response.text)
        assert response.json() == {"error": code}, name

    # Raw-body failures.
    r = await client.post("/decide", content=b"not json", headers={"content-type": "application/json"})
    assert (r.status_code, r.json()) == (400, {"error": "MALFORMED_JSON"})
    r = await client.post("/decide", json=[])
    assert (r.status_code, r.json()) == (400, {"error": "MALFORMED_JSON"})
    r = await client.post(
        "/decide",
        content=b'{"session_id":"S-1","seq":NaN,"type":"LOGIN"}',
        headers={"content-type": "application/json"},
    )
    assert (r.status_code, r.json()) == (400, {"error": "MALFORMED_JSON"})

    # No invalid event took seq 2.
    assert state().accounts["A-1"]["balance"] == balance_before
    r = await post(client, transfer(2, amount=100))
    assert r.status_code == 200
    assert r.json()["decision"] == "APPROVE"
    assert (await post(client, end_event(3))).status_code == 200


async def test_first_seen_null_is_accepted(client):
    await start(client)
    event = transfer(2)
    event["counterparty"]["first_seen"] = None
    r = await post(client, event)
    assert r.status_code == 200
    assert r.json()["decision"] == "APPROVE"


# ---------------------------------------------------------------------------
# Ordering, idempotency
# ---------------------------------------------------------------------------


async def test_duplicate_payload_and_payload_mismatch(client):
    await start(client, balance=1000)
    event = transfer(2, amount=100)
    first = await post(client, event)
    assert first.status_code == 200

    duplicate = {**event, "received_at": "2026-12-10T23:59:59+06:00", "extra": "ignored"}
    second = await post(client, duplicate)
    assert second.status_code == 200
    assert second.json() == first.json()

    changed = {**event, "amount": 200}
    response = await post(client, changed)
    assert response.status_code == 409
    assert response.json() == {"error": "PAYLOAD_MISMATCH"}


async def test_duplicate_of_a_pending_seq_uses_the_same_future(client):
    await start(client, gap=500)
    event = transfer(3)
    first_task = asyncio.create_task(post(client, event))
    await asyncio.sleep(0.02)
    second_task = asyncio.create_task(post(client, event))
    await asyncio.sleep(0.02)
    await post(client, transfer(2))
    first, second = await asyncio.gather(first_task, second_task)
    assert first.status_code == second.status_code == 200
    assert first.json() == second.json()


async def test_gap_timeout_then_late_stale(client):
    await start(client, gap=100)
    r = await post(client, transfer(3))
    assert r.status_code == 200
    assert r.json()["decision"] == "APPROVE"

    late = await post(client, transfer(2))
    assert late.status_code == 409
    assert late.json() == {"error": "STALE_SEQ"}
    assert 2 not in state().processed


async def test_multiple_missing_slots_given_up(client):
    await start(client, gap=100)
    r = await post(client, transfer(5))
    assert r.status_code == 200

    for seq in (2, 3, 4):
        response = await post(client, transfer(seq))
        assert response.status_code == 409
        assert response.json() == {"error": "STALE_SEQ"}


async def test_slow_compile_is_not_given_up_as_a_gap(client, monkeypatch):
    real_compile = session_module.compile_ruleset

    async def slow_compile(raw, previous=None):
        await asyncio.sleep(0.3)
        return await real_compile(raw, previous)

    monkeypatch.setattr(session_module, "compile_ruleset", slow_compile)
    # Even with a 100 ms gap, seq 1 is being processed, not missing.
    response = await start(client, gap=100)
    assert response.status_code == 200
    assert state() is not None
    assert (await post(client, transfer(2))).status_code == 200


async def test_processed_cache_survives_session_end(client):
    await start(client, balance=1000)
    salary_event = salary(2, amount=100)
    first = await post(client, salary_event)
    assert (await post(client, end_event(3))).status_code == 200
    second = await post(client, salary_event)
    assert second.status_code == 200
    assert second.json() == first.json()


# ---------------------------------------------------------------------------
# Compilation failures and failure isolation
# ---------------------------------------------------------------------------


async def test_compilation_failure_start_and_duplicate(client, monkeypatch):
    real_compile = session_module.compile_ruleset

    async def fake_compile(raw, previous=None):
        if raw.get("version") == "FAIL":
            raise CompilationError("forced")
        return await real_compile(raw, previous)

    monkeypatch.setattr(session_module, "compile_ruleset", fake_compile)

    rs = ruleset(version="FAIL", rules=[rule("R", "If the amount is at least 1, hold it as mule activity, and keep checking the rest.")])
    first = await start(client, rs=rs)
    assert first.status_code == 422
    assert first.json() == {"error": "COMPILATION_FAILED"}
    assert state() is not None

    # The night keeps its default-only ruleset.
    r = await post(client, transfer(2, amount=100))
    assert r.status_code == 200
    assert r.json()["decision"] == "APPROVE"

    duplicate = await post(client, start_event(rs=rs))
    assert duplicate.status_code == 422
    assert duplicate.json() == {"error": "COMPILATION_FAILED"}


async def test_failed_rules_update_keeps_previous(client, monkeypatch):
    real_compile = session_module.compile_ruleset

    async def fake_compile(raw, previous=None):
        if raw.get("version") == "FAIL":
            raise CompilationError("forced")
        return await real_compile(raw, previous)

    monkeypatch.setattr(session_module, "compile_ruleset", fake_compile)

    good = ruleset(
        version="OK",
        rules=[rule("H", "If the amount is at least 5000, hold it as mule activity, and keep checking the rest.")],
    )
    assert (await start(client, rs=good)).status_code == 200

    update = envelope("S-1", 2, "RULES_UPDATE")
    update["rules"] = ruleset(version="FAIL", rules=[rule("X", "If the amount is at least 1, decline it as card testing, and don't check any further rules.")])
    r = await post(client, update)
    assert r.status_code == 422
    assert r.json() == {"error": "COMPILATION_FAILED"}

    # The old rule still applies.
    r = await post(client, transfer(3, amount=6000))
    assert r.json()["decision"] == "HOLD"
    assert r.json()["matched_rules"] == ["H"]


async def test_forced_money_exception_stores_500_and_advances(client, monkeypatch):
    await start(client, balance=1000)
    before = state().accounts["A-1"]["balance"]

    def boom(event, state):
        raise RuntimeError("forced")

    monkeypatch.setattr(session_module, "process_money", boom)
    r = await post(client, transfer(2, amount=100))
    assert r.status_code == 500
    assert r.json() == {"error": "INTERNAL_ERROR"}
    assert state().accounts["A-1"]["balance"] == before

    duplicate = await post(client, transfer(2, amount=100))
    assert duplicate.status_code == 500
    assert duplicate.json() == {"error": "INTERNAL_ERROR"}

    monkeypatch.undo()
    r = await post(client, salary(3, amount=500))
    assert r.status_code == 200
    assert r.json()["balance_after"] == 1500


async def test_forced_non_money_exception_returns_ack_and_enters_history(client, monkeypatch):
    await start(client)

    def boom(event, state):
        raise RuntimeError("forced")

    monkeypatch.setattr(session_module, "process_non_money", boom)
    r = await post(client, login(2))
    assert r.status_code == 200
    assert r.json()["decision"] == "ACK"
    assert 2 in state().event_by_seq

    monkeypatch.undo()
    assert (await post(client, salary(3, amount=100))).status_code == 200


# ---------------------------------------------------------------------------
# Concurrency and isolation
# ---------------------------------------------------------------------------


async def test_burst_cannot_overspend(client):
    await start(client, balance=20000)
    events = [transfer(seq, amount=1000) for seq in range(2, 32)]
    responses = await asyncio.gather(*(post(client, event) for event in events))
    bodies = [response.json() for response in responses]

    assert all(response.status_code == 200 for response in responses)
    assert sum(body["decision"] == "APPROVE" for body in bodies) == 20
    assert sum(body["decision"] == "DECLINE" for body in bodies) == 10
    assert all(
        body["reason_codes"] == ["INSUFFICIENT_FUNDS"]
        for body in bodies
        if body["decision"] == "DECLINE"
    )
    assert state().accounts["A-1"]["balance"] == 0


async def test_sessions_are_isolated(client):
    accounts = [{"account_id": "A-1", "customer_id": "C-1", "balance": 10000}]
    hold_rs = ruleset(
        rules=[rule("H", "If the amount is at least 1000, hold it as mule activity, and keep checking the rest.")]
    )

    await asyncio.gather(
        post(client, start_event(session_id="S-A", accounts=accounts, rs=hold_rs)),
        post(
            client,
            start_event(
                session_id="S-B",
                accounts=[{"account_id": "A-1", "customer_id": "C-1", "balance": 20000}],
                rs=ruleset(),
            ),
        ),
    )

    a, b = await asyncio.gather(
        post(client, transfer(2, amount=1000, session_id="S-A")),
        post(client, transfer(2, amount=1000, session_id="S-B")),
    )
    assert a.json()["decision"] == "HOLD"
    assert a.json()["balance_after"] == 9000
    assert b.json()["decision"] == "APPROVE"
    assert b.json()["balance_after"] == 19000
    assert state("S-A").accounts["A-1"]["balance"] == 9000
    assert state("S-B").accounts["A-1"]["balance"] == 19000
