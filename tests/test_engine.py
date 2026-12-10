"""End-to-end engine tests for the hard cases Night 0 does not cover.

Rules are pre-seeded into the compiler cache, so these tests are offline and
deterministic: they test the bank, not the LLM.
"""
from __future__ import annotations

import asyncio
import json
import os

import pytest

os.environ.setdefault("NW_CACHE_PATH", os.path.join(os.path.dirname(__file__), ".cache_test.json"))
os.environ["OPENROUTER_API_KEY"] = ""  # never call the network from unit tests

from nightwatch.service import NightWatch  # noqa: E402

CUST = {"id": "C-1", "segment": "SALARIED", "age_band": "26-35", "account_age_days": 900,
        "last_active_days": 1, "avg_monthly_out": 20000, "home_geo": "Rajshahi"}
CUST2 = dict(CUST, id="C-2", home_geo="Dhaka")


def ts(minute: int, hour: int = 23) -> str:
    hour += minute // 60
    minute %= 60
    day = 10 + hour // 24
    return f"2026-12-{day:02d}T{hour % 24:02d}:{minute:02d}:00+06:00"


class Night:
    """Tiny DSL to drive one night against an in-process engine."""

    def __init__(self, engine: NightWatch, sid: str, rules: list[tuple[str, dict, int]] | None = None,
                 balances: dict | None = None, capacity: int = 5, gap_ms: int = 300,
                 default=("APPROVE", "NONE")):
        self.e, self.sid, self.seq = engine, sid, 0
        self.balances = balances or {"A-1": 100000, "A-2": 5000}
        self.rules = rules or []
        self.capacity, self.gap_ms, self.default = capacity, gap_ms, default

    def ruleset(self, version="R-1", rules=None):
        rs = []
        for i, (text, compiled, prio) in enumerate(rules if rules is not None else self.rules):
            self.e.compiler.seed(text, compiled)
            rs.append({"id": f"R-{i+1:02d}", "priority": prio, "enabled": True, "text": text})
        return {"version": version, "default": {"decision": self.default[0], "reason": self.default[1]}, "rules": rs}

    def ev(self, type_: str, minute: int, seq: int | None = None, **fields) -> dict:
        if seq is None:
            self.seq += 1
            seq = self.seq
        t = ts(minute)
        return {"session_id": self.sid, "seq": seq, "type": type_, "ts": t, "received_at": t, **fields}

    def start(self) -> dict:
        accounts = [{"account_id": a, "customer_id": "C-" + a[2:], "balance": b} for a, b in self.balances.items()]
        return self.ev("SESSION_START", 0, config={
            "night_start": ts(0), "night_end": ts(0, 4), "hold_capacity_per_hour": self.capacity,
            "gap_timeout_ms": self.gap_ms, "accounts": accounts, "rules": self.ruleset()})

    def transfer(self, minute, amount, acct="A-1", cust=CUST, payee="X-9", first_seen=None, rail="NPSB",
                 device="D-1", geo="Dhaka", memo=None, seq=None):
        f = dict(customer=cust, account_id=acct, amount=amount, rail=rail, device_id=device, geo=geo,
                 counterparty={"account_id": payee, "bank": "Eastern Bank", "name": "P", "first_seen": first_seen})
        if memo is not None:
            f["memo"] = memo
        return self.ev("TRANSFER", minute, seq=seq, **f)

    async def send(self, event) -> tuple[int, dict]:
        raw = event if isinstance(event, (bytes, str)) else json.dumps(event)
        return await self.e.handle(raw.encode() if isinstance(raw, str) else raw)


def run(coro):
    return asyncio.run(coro)


HOLD_BIG = ("Hold it with no fraud reason and keep checking the rest if the amount is at least 10000.",
            {"when": {"fact": "event.amount", "op": "gte", "value": 10000},
             "decision": "HOLD", "reason": "NONE", "freeze": False, "stop": False}, 10)
DECLINE_HUGE_FREEZE = ("Decline it as mule activity, freeze the account and don't check any further rules if the amount is at least 50000.",
                       {"when": {"fact": "event.amount", "op": "gte", "value": 50000},
                        "decision": "DECLINE", "reason": "MULE_ACTIVITY", "freeze": True, "stop": True}, 5)


# ---------------------------------------------------------------------------
def test_ack_shape_and_money_in():
    async def go():
        n = Night(NightWatch(), "S-a")
        assert await n.send(n.start()) == (200, {"decision": "ACK", "reason_codes": ["NONE"], "matched_rules": [], "actions": []})
        st, b = await n.send(n.ev("SALARY_CREDIT", 1, customer=CUST, account_id="A-1", amount=500, source="ACME"))
        assert st == 200 and b["decision"] == "APPROVE" and b["balance_after"] == 100500 and b["reason_codes"] == ["NONE"]
    run(go())


def test_hold_then_verdicts_and_capacity():
    async def go():
        n = Night(NightWatch(), "S-b", rules=[HOLD_BIG], capacity=2)
        await n.send(n.start())
        _, b1 = await n.send(n.transfer(1, 10000))
        assert b1["decision"] == "HOLD" and b1["balance_after"] == 90000
        _, b2 = await n.send(n.transfer(2, 10000))
        assert b2["decision"] == "HOLD" and b2["balance_after"] == 80000
        _, b3 = await n.send(n.transfer(3, 10000))  # capacity of hour 23 used up
        assert b3["decision"] == "APPROVE" and b3["reason_codes"] == ["HOLD_CAPACITY_EXCEEDED"]
        assert b3["matched_rules"] == ["R-01"] and b3["balance_after"] == 70000
        # FRAUD on seq 2 releases; LEGIT on seq 3 (approved, not a hold) has no effect
        await n.send(n.ev("ANALYST_VERDICT", 4, ref_seq=2, verdict="FRAUD"))
        await n.send(n.ev("ANALYST_VERDICT", 5, ref_seq=4, verdict="LEGIT"))
        _, b = await n.send(n.ev("SALARY_CREDIT", 6, customer=CUST, account_id="A-1", amount=1, source="x"))
        assert b["balance_after"] == 80001
        # repeated verdict changes nothing
        await n.send(n.ev("ANALYST_VERDICT", 7, ref_seq=2, verdict="LEGIT"))
        _, b = await n.send(n.ev("SALARY_CREDIT", 8, customer=CUST, account_id="A-1", amount=1, source="x"))
        assert b["balance_after"] == 80002
        # new hour -> capacity is back
        _, b = await n.send(n.transfer(61, 10000))
        assert b["decision"] == "HOLD"
    run(go())


def test_freeze_insufficient_and_internal():
    async def go():
        n = Night(NightWatch(), "S-c", rules=[DECLINE_HUGE_FREEZE])
        await n.send(n.start())
        _, b = await n.send(n.transfer(1, 3000, acct="A-2", cust=CUST2, rail="INTERNAL", payee="A-1"))
        assert b["decision"] == "APPROVE" and b["balance_after"] == 2000
        _, b = await n.send(n.transfer(2, 2001, acct="A-2", cust=CUST2))
        assert b["reason_codes"] == ["INSUFFICIENT_FUNDS"] and b["matched_rules"] == [] and b["balance_after"] == 2000
        _, b = await n.send(n.transfer(3, 60000))
        assert b["decision"] == "DECLINE" and b["actions"] == [{"type": "FREEZE", "account_id": "A-1"}]
        assert b["balance_after"] == 103000  # 100000 + 3000 internal credit
        _, b = await n.send(n.transfer(4, 10))
        assert b["reason_codes"] == ["ACCOUNT_FROZEN"] and b["actions"] == []
        _, b = await n.send(n.ev("REMITTANCE_IN", 5, customer=CUST, account_id="A-1", amount=7, source_country="AE"))
        assert b["decision"] == "APPROVE" and b["balance_after"] == 103007  # credits still land
    run(go())


def test_duplicates_mismatch_stale_and_gap_timeout():
    async def go():
        n = Night(NightWatch(), "S-d", gap_ms=200)
        await n.send(n.start())
        e2 = n.transfer(1, 100)
        first = await n.send(e2)
        assert await n.send(dict(e2, received_at=ts(2))) == first  # duplicate -> same answer
        assert await n.send(dict(e2, amount=101)) == (409, {"error": "PAYLOAD_MISMATCH"})
        # seq 3 is lost: seq 4 waits ~gap timeout, then is applied
        e4 = n.transfer(5, 100, seq=4)
        t0 = asyncio.get_running_loop().time()
        st, b = await n.send(e4)
        assert st == 200 and b["decision"] == "APPROVE"
        assert asyncio.get_running_loop().time() - t0 >= 0.18
        late3 = n.transfer(3, 100, seq=3)
        assert await n.send(late3) == (409, {"error": "STALE_SEQ"})
    run(go())


def test_out_of_order_wave_and_duplicate_while_buffered():
    async def go():
        n = Night(NightWatch(), "S-e", gap_ms=1500)
        await n.send(n.start())
        e2, e3, e4 = n.transfer(1, 100), n.transfer(2, 200), n.transfer(3, 300)
        r = await asyncio.gather(n.send(e4), n.send(e4), n.send(e3), n.send(e2))
        assert [x[1]["balance_after"] for x in r] == [99400, 99400, 99700, 99900]
    run(go())


def test_validation_errors():
    async def go():
        n = Night(NightWatch(), "S-f")
        assert await n.send(b"{not json") == (400, {"error": "MALFORMED_JSON"})
        assert await n.send(b"[1,2]") == (400, {"error": "MALFORMED_JSON"})
        assert (await n.send(n.ev("LOGIN", 1, seq=2, customer=CUST, device_id="D", geo="x", success=True)))[1] == {"error": "UNKNOWN_SESSION"}
        await n.send(n.start())
        bad = n.transfer(1, 100, seq=2)
        assert (await n.send(dict(bad, amount=0)))[1] == {"error": "INVALID_FIELD"}
        assert (await n.send(dict(bad, amount=10.5)))[1] == {"error": "INVALID_FIELD"}
        assert (await n.send(dict(bad, amount=True)))[1] == {"error": "INVALID_FIELD"}
        assert (await n.send(dict(bad, rail="SWIFT")))[1] == {"error": "INVALID_FIELD"}
        assert (await n.send(dict(bad, ts="2026-12-10 23:00")))[1] == {"error": "INVALID_FIELD"}
        assert (await n.send({k: v for k, v in bad.items() if k != "device_id"}))[1] == {"error": "MISSING_FIELD"}
        assert (await n.send(dict(bad, geo=None)))[1] == {"error": "MISSING_FIELD"}
        assert (await n.send(dict(bad, type="TELEPORT")))[1] == {"error": "UNKNOWN_TYPE"}
        assert (await n.send(dict(bad, account_id="A-404")))[1] == {"error": "UNKNOWN_ACCOUNT"}
        assert (await n.send(dict(bad, rail="INTERNAL")))[1] == {"error": "UNKNOWN_ACCOUNT"}  # X-9 not ours
        # invalid events do not take the seq's turn: the valid seq 2 still works
        st, b = await n.send(bad)
        assert st == 200 and b["decision"] == "APPROVE"
        # memo may be null; first_seen key required
        ok = n.transfer(2, 100, memo=None, seq=3)
        ok["memo"] = None
        assert (await n.send(ok))[0] == 200
        cp = n.transfer(3, 100, seq=4)
        del cp["counterparty"]["first_seen"]
        assert (await n.send(cp))[1] == {"error": "MISSING_FIELD"}
    run(go())


def test_features_windows_keys_and_missing():
    async def go():
        rules = [("feature probe", {"when": {"all": [
            {"fact": "f.out_count_10m", "op": "gte", "value": 0},
            {"fact": "f.card_30m", "op": "is_missing", "value": None},
            {"fact": "f.senders_15m", "op": "gte", "value": 0},
            {"fact": "f.payers_60m", "op": "gte", "value": 0},
            {"fact": "f.out_sum_30m_inc", "op": "gte", "value": 0},
            {"fact": "f.tr_max_60m", "op": "gte", "value": 0},
            {"fact": "f.last_memo", "op": "is_missing", "value": None},
            {"fact": "counterparty.mins_since_beneficiary_add", "op": "gte", "value": 0},
            {"fact": "txn.amount_pct_of_monthly_avg", "op": "gte", "value": 0},
            {"fact": "account.balance", "op": "gte", "value": 0},
            {"fact": "f.risk_score", "op": "is_missing", "value": None},
        ]}, "decision": "APPROVE", "reason": "NONE", "freeze": False, "stop": False}, 1)]
        n = Night(NightWatch(), "S-g", rules=rules, balances={"A-1": 100000, "A-2": 100000})
        await n.send(n.start())
        await n.send(n.ev("BENEFICIARY_ADD", 0, customer=CUST, beneficiary={"account_id": "X-9", "bank": "b", "name": "n"}))
        await n.send(n.transfer(1, 1000, memo="hello"))                       # A-1 -> X-9
        await n.send(n.transfer(2, 2000, acct="A-2", cust=CUST2))             # A-2 -> X-9
        await n.send(n.transfer(11, 500))                                      # 10 minutes later, no memo
        _, b = await n.send(n.transfer(12, 4000))                             # current
        f = b["facts"]
        assert f["f.out_count_10m"] == 1          # seq at minute 11 (minute 2 is A-2, minute 1 outside window? [2,12])
        assert f["f.card_30m"] is None            # transfer has no card_id -> missing
        assert f["f.senders_15m"] == 2            # A-1 and A-2, current counts (A-1 again)
        assert f["f.payers_60m"] == 2             # earlier only: A-1, A-2
        assert f["f.out_sum_30m_inc"] == 1000 + 500 + 4000
        assert f["f.tr_max_60m"] == 1000
        assert f["f.last_memo"] is None           # latest transfer had no memo
        assert f["counterparty.mins_since_beneficiary_add"] == 12
        assert f["txn.amount_pct_of_monthly_avg"] == 20
        assert f["account.balance"] == 100000 - 1000 - 500
        assert "f.risk_score" not in f            # not in the keyword table: not echoed
        assert b["matched_rules"] == ["R-01"]
    run(go())


def test_window_boundaries_inclusive():
    async def go():
        rules = [("w", {"when": {"fact": "f.out_count_10m", "op": "gte", "value": 1},
                        "decision": "HOLD", "reason": "NONE", "freeze": False, "stop": True}, 1)]
        n = Night(NightWatch(), "S-h", rules=rules)
        await n.send(n.start())
        await n.send(n.transfer(1, 10))
        _, b = await n.send(n.transfer(11, 10))   # exactly 10 minutes later: inside
        assert b["facts"]["f.out_count_10m"] == 1 and b["decision"] == "HOLD"
        _, b = await n.send(n.transfer(30, 10))   # 19 minutes after the hold: outside
        assert b["facts"]["f.out_count_10m"] == 0
    run(go())


def test_severity_reasons_and_stop():
    async def go():
        r1 = ("a", {"when": {"all": []}, "decision": "HOLD", "reason": "ACCOUNT_TAKEOVER", "freeze": False, "stop": False}, 10)
        r2 = ("b", {"when": {"fact": "event.amount", "op": "gt", "value": 5}, "decision": "DECLINE", "reason": "MULE_ACTIVITY", "freeze": False, "stop": True}, 20)
        r3 = ("c", {"when": {"all": []}, "decision": "APPROVE", "reason": "NONE", "freeze": False, "stop": False}, 30)
        n = Night(NightWatch(), "S-i", rules=[r1, r2, r3])
        await n.send(n.start())
        _, b = await n.send(n.transfer(1, 10))
        assert b["matched_rules"] == ["R-01", "R-02"] and b["decision"] == "DECLINE"
        assert b["reason_codes"] == ["ACCOUNT_TAKEOVER", "MULE_ACTIVITY"]
        _, b = await n.send(n.transfer(2, 3))
        assert b["matched_rules"] == ["R-01", "R-03"] and b["decision"] == "HOLD"
        assert b["reason_codes"] == ["ACCOUNT_TAKEOVER"]
    run(go())


def test_rules_update_and_confirmed_fraud():
    async def go():
        r = ("cf", {"when": {"fact": "counterparty.confirmed_fraud", "op": "eq", "value": True},
                    "decision": "DECLINE", "reason": "MULE_ACTIVITY", "freeze": False, "stop": True}, 1)
        n = Night(NightWatch(), "S-j", rules=[])
        await n.send(n.start())
        await n.send(n.transfer(1, 100))                       # seq 2, approved
        await n.send(n.ev("ANALYST_VERDICT", 2, ref_seq=2, verdict="FRAUD"))
        await n.send(n.ev("RULES_UPDATE", 3, rules=n.ruleset("R-2", [r])))
        _, b = await n.send(n.transfer(4, 100))
        assert b["decision"] == "DECLINE" and b["facts"] == {"counterparty.confirmed_fraud": True}
        _, b = await n.send(n.transfer(5, 100, payee="X-other"))
        assert b["decision"] == "APPROVE" and b["facts"] == {"counterparty.confirmed_fraud": False}
    run(go())


def test_isolation_between_sessions():
    async def go():
        e = NightWatch()
        a, b = Night(e, "S-x"), Night(e, "S-y")
        await asyncio.gather(a.send(a.start()), b.send(b.start()))
        await a.send(a.transfer(1, 50000))
        _, rb = await b.send(b.transfer(1, 1))
        assert rb["balance_after"] == 99999
    run(go())
