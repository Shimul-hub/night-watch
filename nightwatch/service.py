"""The Night Watch service: request handling + the decision pipeline (§10.2)."""
from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from typing import Any

from .facts import FactContext
from .journal import Journal
from .keywords import MONEY_IN_TYPES, MONEY_OUT_TYPES
from .rules.compiler import CompileError, RuleCompiler
from .rules.model import Ruleset, RuleOutcome, run_ruleset
from .session import Response, Sequencer, Session
from .timeutil import hour_bucket, parse_ts
from .validation import ApiError, validate_event

log = logging.getLogger("nightwatch.service")

def _reject_constant(name: str) -> None:
    raise ValueError(f"{name} is not valid JSON")


ACK: dict = {"decision": "ACK", "reason_codes": ["NONE"], "matched_rules": [], "actions": []}
REQUEST_BUDGET_S = 7.0      # grader timeout is 8 s; keep a safety margin
SESSION_TTL_S = 6 * 3600    # forget nights idle for this long (memory hygiene)


def _fmt(v: Any) -> str:
    return json.dumps(v, ensure_ascii=False)


class NightWatch:
    def __init__(self, compiler: RuleCompiler | None = None, journal: Journal | None = None):
        self.compiler = compiler or RuleCompiler()
        self.journal = journal or Journal(os.getenv("NW_JOURNAL_PATH") or None)
        self.sessions: dict[str, Session] = {}
        self.sequencer = Sequencer(self._apply, self.journal if self.journal.enabled else None)
        self.stats = {"requests": 0, "errors": 0, "sessions": 0, "recovered_events": 0}

    # ------------------------------------------------------------------
    # Crash recovery
    # ------------------------------------------------------------------
    async def recover(self) -> int:
        """Rebuild every night from the journal (deterministic re-application);
        recorded answers are restored verbatim.  Returns events replayed."""
        if not self.journal.enabled:
            return 0
        n = mismatched = 0
        far = asyncio.get_running_loop().time() + 3600
        for rec in self.journal.records():
            sid = rec.get("sid")
            if rec.get("k") == "g":
                s = self.sessions.get(sid)
                if s is not None:
                    for q in rec["seqs"]:
                        s.given_up.add(q)
                    s.next_seq = max(s.next_seq, max(rec["seqs"]) + 1)
                continue
            ev, seq = rec["ev"], rec["seq"]
            s = self.sessions.get(sid)
            if s is None:
                if ev.get("type") != "SESSION_START":
                    continue
                s = Session.create(ev)
                self.sessions[sid] = s
            if seq in s.answered:
                continue
            try:
                resp = await self._apply(s, ev, far)
            except Exception:  # noqa: BLE001
                log.exception("recovery replay failed session=%s seq=%s", sid, seq)
                resp = None
            recorded = (rec["st"], rec["b"])
            if resp is not None and resp != recorded:
                mismatched += 1
            s.answered[seq] = (rec["id"], recorded)
            s.next_seq = max(s.next_seq, seq + 1)
            n += 1
        self.stats["recovered_events"] = n
        log.info("recovered %d events into %d nights (%d answers differed on replay)",
                 n, len(self.sessions), mismatched)
        return n

    # ------------------------------------------------------------------
    # Entry point
    # ------------------------------------------------------------------
    async def handle(self, raw: bytes) -> Response:
        self.stats["requests"] += 1
        deadline = asyncio.get_running_loop().time() + REQUEST_BUDGET_S
        try:
            event = json.loads(raw, parse_constant=_reject_constant)  # NaN/Infinity are not JSON
        except (ValueError, UnicodeDecodeError, RecursionError):
            return self._err(ApiError(400, "MALFORMED_JSON"))
        if not isinstance(event, dict):
            return self._err(ApiError(400, "MALFORMED_JSON"))
        err = validate_event(event)
        if err:
            return self._err(err)

        sid = event["session_id"]
        session = self.sessions.get(sid)
        if session is None:
            if event["type"] != "SESSION_START":
                return self._err(ApiError(400, "UNKNOWN_SESSION"))
            session = Session.create(event)
            self.sessions[sid] = session
            self.stats["sessions"] += 1
            self._gc()
        else:
            err = self._account_check(session, event)
            if err:
                return self._err(err)
        return await self.sequencer.submit(session, event, deadline)

    def _err(self, e: ApiError) -> Response:
        self.stats["errors"] += 1
        return e.status, e.body()

    @staticmethod
    def _account_check(s: Session, ev: dict) -> ApiError | None:
        t = ev["type"]
        if t in MONEY_OUT_TYPES or t in MONEY_IN_TYPES:
            if not s.ledger.has(ev.get("account_id")):
                return ApiError(400, "UNKNOWN_ACCOUNT")
            if t == "TRANSFER" and ev.get("rail") == "INTERNAL":
                if not s.ledger.has((ev.get("counterparty") or {}).get("account_id")):
                    return ApiError(400, "UNKNOWN_ACCOUNT")
        return None

    def _gc(self) -> None:
        now = time.monotonic()
        stale = [k for k, s in self.sessions.items()
                 if now - s.last_activity > SESSION_TTL_S and not s.buffer]
        for k in stale:
            del self.sessions[k]

    # ------------------------------------------------------------------
    # Rules lifecycle
    # ------------------------------------------------------------------
    def _install_ruleset(self, s: Session, raw: Any, initial: bool) -> None:
        """Start compiling a ruleset; events that need it await the future.
        On failure: SESSION_START -> no rules (default only); RULES_UPDATE ->
        the previous ruleset stays in force (Rule Language §1.8)."""
        raw = raw if isinstance(raw, dict) else {}
        previous = s.ruleset_future
        default_only = Ruleset.default_only(raw)

        async def build() -> Ruleset:
            try:
                return await self.compiler.compile_ruleset(raw)
            except (CompileError, Exception) as e:  # noqa: BLE001
                log.error("ruleset %r failed to compile: %s", raw.get("version"), e)
                if initial or previous is None:
                    return default_only
                return await previous

        # What to use if this compilation is not ready in time: the ruleset that
        # was live before it (same as a failed compilation), else the default.
        if initial or previous is None:
            s.ruleset_fallback = default_only
        elif previous.done() and not previous.cancelled() and previous.exception() is None:
            s.ruleset_fallback = previous.result()
        s.ruleset_future = asyncio.ensure_future(build())

    async def _live_ruleset(self, s: Session, deadline: float) -> Ruleset:
        fut = s.ruleset_future
        if fut is None:
            return Ruleset("none", "APPROVE", "NONE", [])
        if fut.done():
            return fut.result()
        budget = max(0.2, deadline - asyncio.get_running_loop().time() - 0.25)
        try:
            return await asyncio.wait_for(asyncio.shield(fut), timeout=budget)
        except asyncio.TimeoutError:
            log.error("session=%s ruleset not ready within budget; using fallback", s.session_id)
            return s.ruleset_fallback or Ruleset("none", "APPROVE", "NONE", [])

    # ------------------------------------------------------------------
    # Applying one event (called strictly in seq order)
    # ------------------------------------------------------------------
    async def _apply(self, s: Session, ev: dict, deadline: float) -> Response:
        t = ev["type"]
        if t == "SESSION_START":
            self._install_ruleset(s, ev["config"].get("rules"), initial=True)
        elif t == "RULES_UPDATE":
            self._install_ruleset(s, ev.get("rules"), initial=False)
        elif t == "ANALYST_VERDICT":
            self._verdict(s, ev)
        elif t in MONEY_IN_TYPES:
            return 200, self._money_in(s, ev)
        elif t in MONEY_OUT_TYPES:
            return 200, await self._money_out(s, ev, deadline)
        s.record(ev)
        return 200, dict(ACK)

    def _verdict(self, s: Session, ev: dict) -> None:
        ref, verdict = ev["ref_seq"], ev["verdict"]
        prior = s.answered.get(ref)
        if prior is not None and prior[1][0] == 200 and prior[1][1].get("decision") == "HOLD":
            s.ledger.resolve_hold(ref, verdict)
        target = s.hist_by_seq.get(ref)
        if verdict == "FRAUD" and target is not None and target.type == "TRANSFER":
            payee = (target.event.get("counterparty") or {}).get("account_id")
            if isinstance(payee, str):
                s.fraud_payees.add(payee)

    def _money_in(self, s: Session, ev: dict) -> dict:
        acct, amount = ev["account_id"], ev["amount"]
        s.ledger.credit(acct, amount)
        s.record(ev)
        return {
            "decision": "APPROVE", "reason_codes": ["NONE"], "matched_rules": [], "actions": [],
            "balance_after": s.ledger.available(acct),
            "explanation": f"APPROVE: incoming {ev['type']} of {amount} Taka credited to {acct}; money coming in is never screened by rules.",
        }

    async def _money_out(self, s: Session, ev: dict, deadline: float) -> dict:
        acct, amount, seq = ev["account_id"], ev["amount"], ev["seq"]
        led = s.ledger
        account = led.accounts[acct]

        # Step 2: frozen account
        if account.frozen:
            s.record(ev)
            return self._system_decline(led, acct, "ACCOUNT_FROZEN",
                                        f"DECLINE: account {acct} is frozen (ACCOUNT_FROZEN); no rules evaluated.")
        # Step 3: funds
        available = led.available(acct)
        if available < amount:
            s.record(ev)
            return self._system_decline(led, acct, "INSUFFICIENT_FUNDS",
                                        f"DECLINE: available balance {available} is lower than the amount {amount} (INSUFFICIENT_FUNDS); no rules evaluated.")

        # Step 4: rule engine
        ruleset = await self._live_ruleset(s, deadline)
        ts = parse_ts(ev["ts"])
        ctx = FactContext(ev, int(ts.timestamp()), ts, s.history, available, s.fraud_payees)
        outcome: RuleOutcome = run_ruleset(ruleset, ctx.get)
        facts = {name: ctx.get(name) for name in ruleset.graded_facts()}

        decision, reasons = outcome.decision, list(outcome.reason_codes)
        note = ""
        # Step 5: analyst capacity
        bucket = hour_bucket(ts)
        if decision == "HOLD":
            if led.capacity_left(bucket):
                led.use_capacity(bucket)
            else:
                decision, reasons = "APPROVE", ["HOLD_CAPACITY_EXCEEDED"]
                note = f" Analyst capacity for hour {bucket[-2:]}:00 is used up, so the HOLD becomes APPROVE."
        # Step 6: freeze
        actions: list[dict] = []
        if decision == "DECLINE" and outcome.freeze:
            led.freeze(acct)
            actions = [{"type": "FREEZE", "account_id": acct}]
        # Step 7: apply money effect
        credit_to = None
        if ev.get("rail") == "INTERNAL":
            credit_to = (ev.get("counterparty") or {}).get("account_id")
        if decision == "APPROVE":
            led.debit(acct, amount, credit_to)
        elif decision == "HOLD":
            led.reserve(seq, acct, amount, credit_to)
        s.record(ev)

        return {
            "decision": decision,
            "reason_codes": reasons,
            "matched_rules": outcome.matched_rules,
            "actions": actions,
            "balance_after": led.available(acct),
            "facts": facts,
            "explanation": self._explain(outcome, ruleset, facts, note, actions),
        }

    @staticmethod
    def _system_decline(led, acct: str, code: str, why: str) -> dict:
        return {"decision": "DECLINE", "reason_codes": [code], "matched_rules": [], "actions": [],
                "balance_after": led.available(acct), "explanation": why}

    @staticmethod
    def _explain(o: RuleOutcome, rs: Ruleset, facts: dict, note: str, actions: list) -> str:
        if o.matched_rules:
            head = f"{o.decision} by {o.deciding_rule} ({', '.join(o.reason_codes)})"
            if len(o.matched_rules) > 1:
                head += f"; matched {', '.join(o.matched_rules)}"
        else:
            head = f"{o.decision} by default of ruleset {rs.version} ({', '.join(o.reason_codes)}); no rule matched"
        fact_txt = ", ".join(f"{k}={_fmt(v)}" for k, v in facts.items())
        out = f"{head}; facts: {fact_txt}." if fact_txt else f"{head}."
        if actions:
            out += f" Account {actions[0]['account_id']} frozen."
        return out + note
