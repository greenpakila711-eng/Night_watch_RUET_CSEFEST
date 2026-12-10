"""Per-session state, ordering, gap timer, idempotency and orchestration."""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field
from typing import Any

from common import HttpError, payload_hash
from compiler import CompilationError, compile_ruleset
from facts import MONEY
from ledger import ACK_BODY, process_money, process_non_money
from rules import CompiledRuleset

logger = logging.getLogger("nightwatch.session")


@dataclass
class ProcessedEvent:
    hash: str
    status: int
    body: dict[str, Any]


@dataclass
class PendingEvent:
    event: dict[str, Any]
    hash: str
    future: asyncio.Future
    compile_task: asyncio.Task | None = None


class Session:
    def __init__(self, start_event: dict[str, Any]):
        config = start_event["config"]
        self.session_id = start_event["session_id"]
        self.night_start = config["night_start"]
        self.night_end = config["night_end"]
        self.hold_capacity_per_hour = config["hold_capacity_per_hour"]
        self.gap_timeout_ms = config["gap_timeout_ms"]

        self.accounts: dict[str, dict[str, Any]] = {
            account["account_id"]: {
                "customer_id": account["customer_id"],
                "opening": account["balance"],
                "balance": account["balance"],
            }
            for account in config["accounts"]
        }

        raw_rules = config["rules"]
        default = raw_rules.get("default") or {}
        self.default_decision = default.get("decision", "APPROVE")
        self.default_reason = default.get("reason", "NONE")
        # Before compilation the night exists with its config and accounts but
        # no rules; a failed SESSION_START leaves exactly this state.
        self.ruleset = CompiledRuleset(
            version=raw_rules.get("version", ""),
            default_decision=self.default_decision,
            default_reason=self.default_reason,
            rules=[],
            facts_read=set(),
        )

        self.frozen: set[str] = set()
        self.history: list[dict[str, Any]] = []
        self.event_by_seq: dict[int, dict[str, Any]] = {}
        self.processed: dict[int, ProcessedEvent] = {}
        self.holds: dict[int, dict[str, Any]] = {}
        self.applied_verdicts: dict[int, str] = {}
        self.hold_count: dict[Any, int] = {}
        self.fraud_payees: set[str] = set()
        self.beneficiary_adds: dict[tuple[str, str], Any] = {}

        self.buffer: dict[int, PendingEvent] = {}
        self.next_seq = 1
        self.given_up: set[int] = set()

        self.lock = asyncio.Lock()
        self.wake = asyncio.Event()
        self.gap_deadline: float | None = None
        self.runner_active = False
        self.runner_task: asyncio.Task | None = None

    # ------------------------------------------------------------------
    # Public entry point
    # ------------------------------------------------------------------

    async def submit(self, event: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        seq = event["seq"]
        digest = payload_hash(event)
        loop = asyncio.get_running_loop()
        future: asyncio.Future | None = None

        async with self.lock:
            if seq in self.processed:
                record = self.processed[seq]
                if record.hash != digest:
                    raise HttpError(409, "PAYLOAD_MISMATCH")
                return record.status, record.body

            if seq in self.buffer:
                pending = self.buffer[seq]
                if pending.hash != digest:
                    raise HttpError(409, "PAYLOAD_MISMATCH")
                future = pending.future
            elif seq < self.next_seq:
                raise HttpError(409, "STALE_SEQ")
            else:
                future = loop.create_future()
                pending = PendingEvent(event=event, hash=digest, future=future)
                if event["type"] == "RULES_UPDATE":
                    pending.compile_task = asyncio.create_task(
                        compile_ruleset(event["rules"], self.ruleset)
                    )
                elif event["type"] == "SESSION_START":
                    pending.compile_task = asyncio.create_task(
                        compile_ruleset(event["config"]["rules"], None)
                    )
                self.buffer[seq] = pending
                self.wake.set()
                if not self.runner_active:
                    self.runner_active = True
                    self.runner_task = asyncio.create_task(self._run())

        try:
            # Shield the shared future so one request timing out cannot cancel
            # the answer every duplicate is awaiting.
            return await asyncio.wait_for(asyncio.shield(future), timeout=7.0)
        except asyncio.TimeoutError:
            raise HttpError(500, "INTERNAL_ERROR")

    # ------------------------------------------------------------------
    # Serial runner
    # ------------------------------------------------------------------

    async def _run(self) -> None:
        while True:
            pending: PendingEvent | None = None
            deadline: float | None = None
            async with self.lock:
                candidate = self.buffer.get(self.next_seq)
                if candidate is not None:
                    pending = candidate
                    self.gap_deadline = None
                else:
                    higher = any(seq > self.next_seq for seq in self.buffer)
                    if not higher:
                        self.runner_active = False
                        self.gap_deadline = None
                        return
                    if self.gap_deadline is None:
                        self.gap_deadline = (
                            time.monotonic() + self.gap_timeout_ms / 1000.0
                        )
                    deadline = self.gap_deadline

            if pending is not None:
                status, body, append_history = await self._process(pending)
                async with self.lock:
                    seq = self.next_seq
                    self.processed[seq] = ProcessedEvent(
                        hash=pending.hash, status=status, body=body
                    )
                    if append_history:
                        self.history.append(pending.event)
                        self.event_by_seq[seq] = pending.event
                    if self.buffer.get(seq) is pending:
                        del self.buffer[seq]
                    self.next_seq += 1
                    self.gap_deadline = None
                    if not pending.future.done():
                        pending.future.set_result((status, body))
                    self.wake.set()
                continue

            # Wait for the next arrival or for the gap timer.
            timeout = max(0.0, (deadline or time.monotonic()) - time.monotonic())
            try:
                await asyncio.wait_for(self.wake.wait(), timeout=timeout)
                self.wake.clear()
            except asyncio.TimeoutError:
                async with self.lock:
                    if self.next_seq not in self.buffer:
                        higher = any(seq > self.next_seq for seq in self.buffer)
                        if higher:
                            self.given_up.add(self.next_seq)
                            self.next_seq += 1
                            self.gap_deadline = None

    # ------------------------------------------------------------------
    # Processing (compute then commit)
    # ------------------------------------------------------------------

    async def _process(self, pending: PendingEvent) -> tuple[int, dict[str, Any], bool]:
        event = pending.event
        event_type = event["type"]
        snapshot = self._snapshot()
        try:
            if event_type == "SESSION_START":
                return await self._process_start(pending)
            if event_type == "RULES_UPDATE":
                return await self._process_update(pending)
            if event_type in MONEY:
                status, body = process_money(event, self)
            else:
                status, body = process_non_money(event, self)
            return status, body, True
        except Exception as exc:  # noqa: BLE001 - failure guard
            logger.exception(
                "unexpected processing failure session=%s seq=%s: %s",
                self.session_id,
                event.get("seq"),
                type(exc).__name__,
            )
            self._restore(snapshot)
            if event_type in MONEY:
                return 500, {"error": "INTERNAL_ERROR"}, False
            # Non-money events have a fixed ACK; never fabricate a decision.
            return 200, dict(ACK_BODY), True

    async def _process_start(self, pending: PendingEvent) -> tuple[int, dict[str, Any], bool]:
        event = pending.event
        try:
            task = pending.compile_task
            ruleset = await task if task is not None else await compile_ruleset(
                event["config"]["rules"], None
            )
            self.ruleset = ruleset
            return 200, dict(ACK_BODY), True
        except CompilationError:
            # The night already exists with config and accounts, and keeps the
            # default-only ruleset.
            return 422, {"error": "COMPILATION_FAILED"}, True
        except Exception as exc:  # noqa: BLE001
            logger.exception(
                "SESSION_START compile failure session=%s seq=%s: %s",
                self.session_id,
                event.get("seq"),
                type(exc).__name__,
            )
            return 422, {"error": "COMPILATION_FAILED"}, True

    async def _process_update(self, pending: PendingEvent) -> tuple[int, dict[str, Any], bool]:
        event = pending.event
        previous = self.ruleset
        try:
            task = pending.compile_task
            ruleset = await task if task is not None else await compile_ruleset(
                event["rules"], previous
            )
            self.ruleset = ruleset
            return 200, dict(ACK_BODY), True
        except CompilationError:
            self.ruleset = previous
            return 422, {"error": "COMPILATION_FAILED"}, True
        except Exception as exc:  # noqa: BLE001
            logger.exception(
                "RULES_UPDATE compile failure session=%s seq=%s: %s",
                self.session_id,
                event.get("seq"),
                type(exc).__name__,
            )
            self.ruleset = previous
            # A provider/harness bug must never fabricate a 500 for a rules
            # event; keep the previous ruleset and acknowledge.
            return 200, dict(ACK_BODY), True

    # ------------------------------------------------------------------
    # Failure isolation helpers
    # ------------------------------------------------------------------

    def _snapshot(self) -> dict[str, Any]:
        return {
            "balances": {aid: account["balance"] for aid, account in self.accounts.items()},
            "frozen": set(self.frozen),
            "holds": {seq: dict(hold) for seq, hold in self.holds.items()},
            "hold_count": dict(self.hold_count),
            "fraud_payees": set(self.fraud_payees),
            "applied_verdicts": dict(self.applied_verdicts),
            "beneficiary_adds": dict(self.beneficiary_adds),
        }

    def _restore(self, snapshot: dict[str, Any]) -> None:
        for account_id, balance in snapshot["balances"].items():
            if account_id in self.accounts:
                self.accounts[account_id]["balance"] = balance
        self.frozen = snapshot["frozen"]
        self.holds = snapshot["holds"]
        self.hold_count = snapshot["hold_count"]
        self.fraud_payees = snapshot["fraud_payees"]
        self.applied_verdicts = snapshot["applied_verdicts"]
        self.beneficiary_adds = snapshot["beneficiary_adds"]


class SessionManager:
    def __init__(self) -> None:
        self.sessions: dict[str, Session] = {}

    def get(self, session_id: str) -> Session | None:
        return self.sessions.get(session_id)

    def ensure_started(self, event: dict[str, Any]) -> Session:
        session_id = event["session_id"]
        session = self.sessions.get(session_id)
        if session is None:
            session = Session(event)
            self.sessions[session_id] = session
        return session

    def clear(self) -> None:
        self.sessions.clear()
