"""Golden replay of the official Night 0 (P-03) scenario."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from tests.runner import load_scenario, run_scenario

SCENARIO = Path(__file__).resolve().parent / "scenarios" / "night_0.json"


def _delivery(scenario: dict, seq: int) -> dict:
    return next(d for d in scenario["deliveries"] if d["event"]["seq"] == seq)


async def test_night_0_golden_replay():
    scenario = load_scenario(SCENARIO)
    diffs = await run_scenario(scenario, strict_facts=True)
    assert diffs == [], diffs


async def test_night_0_seq_6_facts_and_consequences(client):
    scenario = load_scenario(SCENARIO)
    assert await run_scenario(scenario) == []

    delivery = _delivery(scenario, 6)
    response = await client.post("/decide", json=delivery["event"])
    assert response.status_code == 200
    body = response.json()

    assert body["decision"] == "HOLD"
    assert body["reason_codes"] == ["ACCOUNT_TAKEOVER"]
    assert body["matched_rules"] == ["R-ATO-03"]
    assert body["balance_after"] == 65000
    assert body["facts"] == {
        "f.failed_logins_45m": 2,
        "f.mins_since_sim_swap": 15,
        "f.out_count_10m": 0,
        "counterparty.is_new": True,
    }


async def test_night_0_duplicate_returns_stored_response(client):
    scenario = load_scenario(SCENARIO)
    assert await run_scenario(scenario) == []

    delivery = _delivery(scenario, 6)
    first = await client.post("/decide", json=delivery["event"])
    second = await client.post(
        "/decide",
        json={**delivery["event"], "received_at": "2026-12-10T23:59:59+06:00"},
    )
    assert first.status_code == second.status_code == 200
    assert first.json() == second.json()


async def test_night_0_out_of_order_wave(client):
    """Seq 4 arrives before seq 3; both still process in seq order."""

    scenario = load_scenario(SCENARIO)

    start = _delivery(scenario, 1)["event"]
    assert (await client.post("/decide", json=start)).status_code == 200

    four = _delivery(scenario, 4)["event"]
    three = _delivery(scenario, 3)["event"]

    task = asyncio.create_task(client.post("/decide", json=four))
    await asyncio.sleep(0.1)
    response_three = await client.post("/decide", json=three)
    response_four = await task

    assert response_three.status_code == 200
    assert response_four.status_code == 200
    assert response_three.json()["decision"] == "ACK"
    assert response_four.json()["decision"] == "ACK"
