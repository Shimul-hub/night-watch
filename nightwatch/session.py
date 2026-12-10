"""One simulated night: ordering, idempotency, ledger, history and live rules.

Concurrency model
-----------------
Everything runs on a single asyncio event loop.  Each night owns a reorder
buffer; exactly one "pump" coroutine per night applies events strictly in seq
order, so the night's state is never touched concurrently and no locks are
needed.  Many nights progress in parallel.

Ordering (Problem Statement §6, §8.4)
-------------------------------------
* seq == next  -> applied immediately (then the buffer is drained).
* seq >  next  -> buffered; the HTTP request waits for its own answer.  If the
  missing seq does not arrive within gap_timeout_ms, every missing seq below
  the lowest buffered one is *given up* and the night moves on.
* seq <  next and never applied -> 409 STALE_SEQ.
* a seq already seen -> the stored answer (same payload) or 409 PAYLOAD_MISMATCH.
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from dataclasses import dataclass, field
from typing import Any

from .facts import HistEvent
from .ledger import Ledger
from .rules.model import Ruleset
from .timeutil import epoch, parse_ts

log = logging.getLogger("nightwatch.session")

Response = tuple[int, dict]


def payload_identity(event: dict) -> str:
    """Identity of a delivery: the whole event except the network receive time."""
    body = {k: v for k, v in event.items() if k != "received_at"}
    return json.dumps(body, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


@dataclass(slots=True)
class Pending:
    event: dict
    identity: str
    future: asyncio.Future
    deadline: float  # loop time by which this request must be answered


@dataclass
class Session:
    session_id: str
    config: dict
    ledger: Ledger
    gap_timeout_s: float
    next_seq: int = 1
    buffer: dict[int, Pending] = field(default_factory=dict)
    answered: dict[int, tuple[str, Response]] = field(default_factory=dict)
    given_up: set[int] = field(default_factory=set)
    history: list[HistEvent] = field(default_factory=list)
    hist_by_seq: dict[int, HistEvent] = field(default_factory=dict)
    fraud_payees: set[str] = field(default_factory=set)
    # live ruleset: a future so events can await a compilation still in flight
    ruleset_future: asyncio.Future | None = None
    ruleset_fallback: Ruleset | None = None
    created: float = field(default_factory=time.monotonic)
    last_activity: float = field(default_factory=time.monotonic)
    _pumping: bool = False
    _gap_handle: asyncio.TimerHandle | None = None
    _gap_for: int | None = None

    @classmethod
    def create(cls, event: dict) -> "Session":
        cfg = event["config"]
        return cls(
            session_id=event["session_id"],
            config=cfg,
            ledger=Ledger.from_config(cfg),
            gap_timeout_s=max(0.05, int(cfg.get("gap_timeout_ms", 1500)) / 1000.0),
            next_seq=int(event["seq"]),
        )

    # ------------------------------------------------------------------
    def record(self, event: dict) -> HistEvent:
        ts = parse_ts(event["ts"])
        h = HistEvent(seq=event["seq"], type=event["type"], t=epoch(ts), event=event)
        self.history.append(h)
        self.hist_by_seq[h.seq] = h
        return h


class Sequencer:
    """Drives a Session's reorder buffer.  `processor(session, event, deadline)`
    applies one event and returns its (status, body)."""

    def __init__(self, processor, journal=None):
        self.processor = processor
        self.journal = journal  # optional write-ahead journal (crash recovery)

    async def submit(self, s: Session, event: dict, deadline: float) -> Response:
        seq = event["seq"]
        ident = payload_identity(event)
        s.last_activity = time.monotonic()

        done = s.answered.get(seq)
        if done is not None:
            stored_ident, resp = done
            return resp if stored_ident == ident else (409, {"error": "PAYLOAD_MISMATCH"})
        waiting = s.buffer.get(seq)
        if waiting is not None:
            if waiting.identity != ident:
                return (409, {"error": "PAYLOAD_MISMATCH"})
            return await asyncio.shield(waiting.future)
        if seq < s.next_seq:  # its turn was given up (never applied)
            return (409, {"error": "STALE_SEQ"})

        fut = asyncio.get_running_loop().create_future()
        s.buffer[seq] = Pending(event, ident, fut, deadline)
        self._kick(s)
        return await asyncio.shield(fut)

    # ------------------------------------------------------------------
    def _kick(self, s: Session) -> None:
        if not s._pumping:
            s._pumping = True
            asyncio.get_running_loop().create_task(self._pump(s))

    async def _pump(self, s: Session) -> None:
        try:
            while True:
                item = s.buffer.get(s.next_seq)
                if item is None:
                    break
                self._cancel_gap(s)
                try:
                    resp = await self.processor(s, item.event, item.deadline)
                except Exception:  # never let one event wedge the night
                    log.exception("processing failed session=%s seq=%s", s.session_id, s.next_seq)
                    resp = (500, {"error": "INTERNAL"})
                # journal + store before releasing so duplicates (and restarts) see the answer
                if self.journal is not None:
                    self.journal.applied(s.session_id, s.next_seq, item.identity, item.event, resp[0], resp[1])
                s.answered[s.next_seq] = (item.identity, resp)
                del s.buffer[s.next_seq]
                s.next_seq += 1
                if not item.future.done():
                    item.future.set_result(resp)
        finally:
            s._pumping = False
        if s.buffer:
            self._arm_gap(s)

    def _arm_gap(self, s: Session) -> None:
        if s._gap_handle is not None and s._gap_for == s.next_seq:
            return  # already waiting for this missing seq
        self._cancel_gap(s)
        s._gap_for = s.next_seq
        s._gap_handle = asyncio.get_running_loop().call_later(s.gap_timeout_s, self._gap_expired, s, s.next_seq)

    def _cancel_gap(self, s: Session) -> None:
        if s._gap_handle is not None:
            s._gap_handle.cancel()
        s._gap_handle = None
        s._gap_for = None

    def _gap_expired(self, s: Session, missing: int) -> None:
        s._gap_handle = None
        s._gap_for = None
        if s.next_seq != missing or s.next_seq in s.buffer or not s.buffer:
            return
        lowest = min(s.buffer)
        for q in range(s.next_seq, lowest):
            s.given_up.add(q)
        if self.journal is not None:
            self.journal.given_up(s.session_id, list(range(s.next_seq, lowest)))
        log.info("session=%s gave up seq %d..%d", s.session_id, s.next_seq, lowest - 1)
        s.next_seq = lowest
        self._kick(s)
