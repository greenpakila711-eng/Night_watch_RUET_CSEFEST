"""Replay Night-0-format scenario files.

Two modes:

* in-process -- an ASGI transport pointed straight at ``main.app`` (the default)
* public URL -- ``NIGHTWATCH_URL`` or ``--url``

Wave handling follows the statement:

* ``seq`` waves are sent one at a time, in seq order.
* ``ooo`` waves are sent concurrently, in the wave's listed ``order``, with a
  small stagger (at most 100 ms by default).
* ``shuffle`` randomises the order inside a wave (used by burst tests).

Only documented response fields are compared; ``explanation`` is required but
not graded and therefore not compared.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import random
import sys
from pathlib import Path
from typing import Any, Iterable

import httpx

COMPARED_FIELDS = (
    "decision",
    "reason_codes",
    "matched_rules",
    "actions",
    "balance_after",
)


def load_scenario(path: str | Path) -> dict[str, Any]:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def _diff(
    seq: Any,
    expected_status: int,
    expected_body: Any,
    status: int,
    body: Any,
    *,
    strict_facts: bool,
) -> list[dict[str, Any]]:
    diffs: list[dict[str, Any]] = []

    def add(field: str, expected: Any, actual: Any) -> None:
        diffs.append(
            {
                "seq": seq,
                "field": field,
                "expected": expected,
                "actual": actual,
            }
        )

    if status != expected_status:
        add("status", expected_status, status)

    if not isinstance(expected_body, dict):
        if body != expected_body:
            add("body", expected_body, body)
        return diffs

    if not isinstance(body, dict):
        add("body", expected_body, body)
        return diffs

    for field in COMPARED_FIELDS:
        if field in expected_body and body.get(field) != expected_body[field]:
            add(field, expected_body[field], body.get(field))

    if "facts" in expected_body:
        expected_facts = expected_body.get("facts") or {}
        actual_facts = body.get("facts")
        if not isinstance(actual_facts, dict):
            add("facts", expected_facts, actual_facts)
        else:
            for key, value in expected_facts.items():
                if key not in actual_facts:
                    add(f"facts.{key}", value, "<missing>")
                elif actual_facts[key] != value:
                    add(f"facts.{key}", value, actual_facts[key])
            if strict_facts:
                for key in actual_facts:
                    if key not in expected_facts:
                        add(f"facts.{key}", "<absent>", actual_facts[key])

    return diffs


async def _send_one(
    client: httpx.AsyncClient, delivery: dict[str, Any]
) -> tuple[dict[str, Any], int, Any]:
    response = await client.post("/decide", json=delivery["event"])
    try:
        body = response.json()
    except Exception:
        body = response.text
    return delivery, response.status_code, body


def _wave_events(
    deliveries: list[dict[str, Any]], wave: Any
) -> list[dict[str, Any]]:
    return [d for d in deliveries if d.get("wave") == wave]


def _ordered(
    events: list[dict[str, Any]],
    order: Iterable[int] | None,
    shuffle: bool,
) -> list[dict[str, Any]]:
    events = list(events)
    if shuffle:
        random.shuffle(events)
        return events
    if order:
        by_seq = {event["event"].get("seq"): event for event in events}
        ordered = [by_seq[seq] for seq in order if seq in by_seq]
        seen = {id(event) for event in ordered}
        ordered.extend(event for event in events if id(event) not in seen)
        return ordered
    return sorted(events, key=lambda d: d["event"].get("seq", 0))


async def run_scenario(
    scenario: dict[str, Any],
    *,
    url: str | None = None,
    shuffle: bool = False,
    stagger: float = 0.02,
    reset: bool = True,
    strict_facts: bool = False,
) -> list[dict[str, Any]]:
    """Replay a scenario and return a list of differences (empty == pass)."""

    deliveries = scenario.get("deliveries") or []
    waves = {wave.get("kind"): wave for wave in scenario.get("waves") or []}

    transport = None
    if url is None:
        import main  # imported lazily so tests can set the environment first

        if reset:
            main.manager.clear()
        transport = httpx.ASGITransport(app=main.app)

    base_url = url or "http://test"
    diffs: list[dict[str, Any]] = []

    async with httpx.AsyncClient(
        transport=transport, base_url=base_url, timeout=30.0
    ) as client:
        index = 0
        while index < len(deliveries):
            delivery = deliveries[index]
            label = delivery.get("wave")

            # "seq" means one event at a time.  Deliveries are already in seq
            # order, so simply send this one and move on.  Consecutive events
            # that share a non-"seq" label form one concurrent wave.
            if label == "seq":
                delivery, status, body = await _send_one(client, delivery)
                diffs.extend(
                    _diff(
                        delivery["event"].get("seq"),
                        delivery.get("status", 200),
                        delivery.get("body"),
                        status,
                        body,
                        strict_facts=strict_facts,
                    )
                )
                index += 1
                continue

            group = [delivery]
            index += 1
            while index < len(deliveries) and deliveries[index].get("wave") == label:
                group.append(deliveries[index])
                index += 1

            wave = waves.get(label) or {}
            order = wave.get("order") if wave.get("kind") == "ooo" else None
            ordered = _ordered(group, order, shuffle)
            tasks = []
            for position, item in enumerate(ordered):
                tasks.append(asyncio.create_task(_send_one(client, item)))
                if position < len(ordered) - 1 and stagger:
                    await asyncio.sleep(stagger)
            for item, status, body in await asyncio.gather(*tasks):
                diffs.extend(
                    _diff(
                        item["event"].get("seq"),
                        item.get("status", 200),
                        item.get("body"),
                        status,
                        body,
                        strict_facts=strict_facts,
                    )
                )

    return diffs


def print_diffs(session_id: str, diffs: list[dict[str, Any]]) -> None:
    for diff in diffs:
        print(
            f"{session_id} seq={diff['seq']} field={diff['field']} "
            f"expected={diff['expected']!r} actual={diff['actual']!r}"
        )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Replay a Night Watch scenario")
    parser.add_argument("scenario", help="path to a Night-0-format JSON file")
    parser.add_argument(
        "--url",
        default=None,
        help="public base URL; omit for in-process ASGI transport",
    )
    parser.add_argument("--shuffle", action="store_true", help="shuffle each wave")
    parser.add_argument(
        "--stagger",
        type=float,
        default=0.02,
        help="seconds between concurrent sends (default 0.02, max useful 0.1)",
    )
    args = parser.parse_args(argv)

    scenario = load_scenario(args.scenario)
    diffs = asyncio.run(
        run_scenario(
            scenario,
            url=args.url,
            shuffle=args.shuffle,
            stagger=args.stagger,
        )
    )
    session_id = "?"
    if scenario.get("deliveries"):
        session_id = scenario["deliveries"][0]["event"].get("session_id", "?")
    if diffs:
        print_diffs(session_id, diffs)
        print(f"FAILED: {len(diffs)} difference(s)")
        return 1
    print(f"OK: {session_id} ({len(scenario.get('deliveries') or [])} events)")
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
