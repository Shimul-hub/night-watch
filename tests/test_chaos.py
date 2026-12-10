"""Delivery-chaos simulator with an independent ledger oracle and failure minimiser.

For many random nights:
  1. play the night in order against a fresh engine  -> reference answers;
  2. replay it with shuffled waves + duplicates (+ optional drops) against another
     engine -> every answer must be identical (order independence, idempotency);
  3. an independent ledger model re-derives every balance_after from the answers
     (no double debits, holds reserved/released/captured exactly once, internal
     transfers balanced, available never negative);
  4. on failure the event list is shrunk (delta debugging) to a minimal repro.
"""
from __future__ import annotations

import asyncio
import json
import os
import random

os.environ["OPENROUTER_API_KEY"] = ""

from nightwatch.service import NightWatch  # noqa: E402

from .test_engine import ts  # noqa: E402

ACCOUNTS = {"A-1": ("C-1", 60000), "A-2": ("C-2", 20000), "A-3": ("C-3", 5000)}


def cust(cid: str) -> dict:
    return {"id": cid, "segment": "GENERAL", "age_band": "36-45", "account_age_days": 400,
            "last_active_days": 3, "avg_monthly_out": 15000, "home_geo": "Dhaka"}


RULES = [
    ("chaos: freeze big", {"when": {"all": [{"fact": "event.amount", "op": "gte", "value": 15000},
                                             {"fact": "f.out_count_20m", "op": "gte", "value": 2}]},
                           "decision": "DECLINE", "reason": "MULE_ACTIVITY", "freeze": True, "stop": True}, 5),
    ("chaos: hold new payee", {"when": {"all": [{"fact": "counterparty.is_new", "op": "eq", "value": True},
                                                 {"fact": "event.amount", "op": "gt", "value": 3000}]},
                               "decision": "HOLD", "reason": "SOCIAL_ENGINEERING_SCAM", "freeze": False, "stop": False}, 10),
    ("chaos: hold cards", {"when": {"fact": "f.card_cnt_5m", "op": "gte", "value": 2},
                           "decision": "HOLD", "reason": "CARD_TESTING", "freeze": False, "stop": False}, 20),
    ("chaos: fraud payee", {"when": {"fact": "counterparty.confirmed_fraud", "op": "eq", "value": True},
                            "decision": "DECLINE", "reason": "MULE_ACTIVITY", "freeze": False, "stop": True}, 1),
]
RULES_V2 = RULES[:2] + [("chaos: sum", {"when": {"fact": "f.out_sum_30m_inc", "op": "gt", "value": 20000},
                                          "decision": "HOLD", "reason": "ACCOUNT_TAKEOVER", "freeze": False, "stop": False}, 15)]


def new_engine() -> NightWatch:
    eng = NightWatch()
    for text, compiled, _ in RULES + RULES_V2:
        eng.compiler.seed(text, compiled)
    return eng


def ruleset(engine: NightWatch, version: str, rules) -> dict:
    out = []
    for i, (text, compiled, prio) in enumerate(rules):
        engine.compiler.seed(text, compiled)
        out.append({"id": f"R-{i}", "priority": prio, "enabled": True, "text": text})
    return {"version": version, "default": {"decision": "APPROVE", "reason": "NONE"}, "rules": out}


def gen_night(rng: random.Random, n_events: int) -> list[dict]:
    """Events WITHOUT session_id/seq/received_at (added at send time)."""
    events: list[dict] = []
    minute = 0
    accts = list(ACCOUNTS)
    payees = ["X-1", "X-2", "X-3", "A-1", "A-2"]
    for i in range(n_events):
        minute += rng.choice([0, 1, 1, 2, 3])
        a = rng.choice(accts)
        c = cust(ACCOUNTS[a][0])
        kind = rng.random()
        if kind < 0.35:
            payee = rng.choice(payees)
            if payee == a:
                payee = "X-9"
            e = {"type": "TRANSFER", "customer": c, "account_id": a, "amount": rng.choice([500, 2000, 4000, 9000, 16000]),
                 "rail": "INTERNAL" if payee.startswith("A-") else rng.choice(["NPSB", "BEFTN", "RTGS"]),
                 "device_id": "D-" + a, "geo": "Dhaka",
                 "counterparty": {"account_id": payee, "bank": "B", "name": "N",
                                  "first_seen": rng.choice([None, "2026-01-05"])}}
        elif kind < 0.5:
            e = {"type": "CARD_TXN", "customer": c, "account_id": a, "amount": rng.choice([50, 90, 1200]),
                 "card_id": "K-" + a, "merchant": {"id": "M", "category": "GROCERY", "country": "BD"},
                 "entry_mode": "ONLINE"}
        elif kind < 0.6:
            e = {"type": "MFS_CASHOUT", "customer": c, "account_id": a, "amount": rng.choice([1000, 6000]),
                 "agent_id": rng.choice(["G-1", "G-2"]), "geo": "Dhaka"}
        elif kind < 0.7:
            e = {"type": rng.choice(["SALARY_CREDIT", "REMITTANCE_IN"]), "customer": c, "account_id": a,
                 "amount": rng.choice([3000, 25000])}
            e["source" if e["type"] == "SALARY_CREDIT" else "source_country"] = "X"
        elif kind < 0.82 and i > 2:
            e = {"type": "ANALYST_VERDICT", "ref_seq": rng.randint(2, i + 1), "verdict": rng.choice(["FRAUD", "LEGIT"])}
        elif kind < 0.86:
            e = {"type": "RULES_UPDATE", "rules": "V2"}
        else:
            e = {"type": "LOGIN", "customer": c, "device_id": "D-" + a, "geo": "Dhaka", "success": rng.random() < 0.5}
        e["_minute"] = minute
        events.append(e)
    return events


def materialise(engine: NightWatch, sid: str, events: list[dict], capacity: int, gap_ms: int) -> list[dict]:
    accounts = [{"account_id": a, "customer_id": c, "balance": b} for a, (c, b) in ACCOUNTS.items()]
    out = [{"session_id": sid, "seq": 1, "type": "SESSION_START", "ts": ts(0), "received_at": ts(0),
            "config": {"night_start": ts(0), "night_end": ts(0, 4), "hold_capacity_per_hour": capacity,
                       "gap_timeout_ms": gap_ms, "accounts": accounts, "rules": ruleset(engine, "V1", RULES)}}]
    for i, e in enumerate(events):
        body = {k: v for k, v in e.items() if k != "_minute"}
        if body.get("rules") == "V2":
            body["rules"] = ruleset(engine, "V2", RULES_V2)
        # ts strictly increasing with seq: add seconds
        t = ts(1 + e["_minute"]).replace(":00+06:00", f":{min(59, i % 60):02d}+06:00")
        out.append({"session_id": sid, "seq": i + 2, "ts": t, "received_at": t, **body})
    return out


async def play_in_order(events: list[dict]) -> dict[int, tuple]:
    eng = new_engine()
    res = {}
    for e in events:
        res[e["seq"]] = await eng.handle(json.dumps(e).encode())
    return res


async def play_chaos(events: list[dict], rng: random.Random, dup_rate=0.3, max_wave=5,
                     eng: NightWatch | None = None) -> tuple[dict, list]:
    eng = eng or new_engine()
    first = await eng.handle(json.dumps(events[0]).encode())
    res = {1: first}
    dups: list[tuple[int, tuple]] = []
    i = 1
    while i < len(events):
        wave = events[i:i + rng.randint(1, max_wave)]
        i += len(wave)
        deliveries = list(wave) + [e for e in wave if rng.random() < dup_rate]
        rng.shuffle(deliveries)

        async def send(e, delay):
            await asyncio.sleep(delay)
            return e["seq"], await eng.handle(json.dumps(e).encode())

        out = await asyncio.gather(*(send(e, k * 0.004) for k, e in enumerate(deliveries)))
        for seq, r in out:
            if seq in res:
                dups.append((seq, r))
            else:
                res[seq] = r
    return res, dups


def ledger_oracle(events: list[dict], answers: dict[int, tuple]) -> list[str]:
    """Independent re-derivation of every balance_after from the answers."""
    avail = {a: b for a, (_, b) in ACCOUNTS.items()}
    holds: dict[int, tuple[str, int, str | None, bool]] = {}
    errs = []
    for e in events:
        st, body = answers[e["seq"]]
        if st != 200:
            errs.append(f"seq {e['seq']}: status {st} {body}")
            continue
        t = e["type"]
        if t in ("SALARY_CREDIT", "REMITTANCE_IN"):
            avail[e["account_id"]] += e["amount"]
        elif t in ("TRANSFER", "CARD_TXN", "MFS_CASHOUT", "BILL_PAY"):
            a, amt, d = e["account_id"], e["amount"], body["decision"]
            to = e["counterparty"]["account_id"] if e.get("rail") == "INTERNAL" else None
            if d == "APPROVE":
                avail[a] -= amt
                if to:
                    avail[to] += amt
            elif d == "HOLD":
                avail[a] -= amt
                holds[e["seq"]] = (a, amt, to, True)
            if avail[a] < 0:
                errs.append(f"seq {e['seq']}: negative available {avail[a]}")
        elif t == "ANALYST_VERDICT":
            h = holds.get(e["ref_seq"])
            if h and h[3]:
                a, amt, to, _ = h
                holds[e["ref_seq"]] = (a, amt, to, False)
                if e["verdict"] == "FRAUD":
                    avail[a] += amt
                elif to:
                    avail[to] += amt
        if "balance_after" in body and body.get("balance_after") is not None:
            if body["balance_after"] != avail[e["account_id"]]:
                errs.append(f"seq {e['seq']}: balance_after {body['balance_after']} != oracle {avail[e['account_id']]}")
    return errs


def check_night(events: list[dict], seed: int) -> list[str]:
    async def go():
        ref = await play_in_order(events)
        chaos, dups = await play_chaos(events, random.Random(seed))
        errs = []
        for seq, r in ref.items():
            if chaos.get(seq) != r:
                errs.append(f"seq {seq}: chaos {chaos.get(seq)} != in-order {r}")
        for seq, r in dups:
            if r != ref[seq]:
                errs.append(f"duplicate seq {seq}: {r} != {ref[seq]}")
        errs += ledger_oracle(events, ref)
        return errs
    return asyncio.run(go())


def minimise(events: list[dict], fails) -> list[dict]:
    """ddmin over the non-start events (seqs renumbered so the night stays valid)."""
    def renumber(evs):
        out = [evs[0]]
        for k, e in enumerate(evs[1:]):
            out.append(dict(e, seq=k + 2))
        return out
    body = events[1:]
    n = 2
    while len(body) >= 2:
        chunk = max(1, len(body) // n)
        reduced = False
        for start in range(0, len(body), chunk):
            cand = body[:start] + body[start + chunk:]
            if cand and fails(renumber([events[0]] + cand)):
                body, n, reduced = cand, max(n - 1, 2), True
                break
        if not reduced:
            if n >= len(body):
                break
            n = min(len(body), n * 2)
    return renumber([events[0]] + body)


def test_chaos_order_independence_and_ledger():
    for seed in range(25):
        rng = random.Random(seed)
        eng = NightWatch()
        events = materialise(eng, f"S-chaos-{seed}", gen_night(rng, 40), capacity=3, gap_ms=1500)
        errs = check_night(events, seed)
        if errs:
            small = minimise(events, lambda evs: bool(check_night(evs, seed)))
            raise AssertionError(f"seed {seed}: {errs[:5]}\nminimal repro ({len(small)} events):\n"
                                 + "\n".join(json.dumps(e) for e in small))


def test_drop_gives_up_and_late_copy_is_stale():
    async def go():
        rng = random.Random(7)
        eng0 = NightWatch()
        events = materialise(eng0, "S-drop", gen_night(rng, 12), capacity=3, gap_ms=150)
        dropped = events[5]
        kept = [e for e in events if e is not dropped]
        ref = new_engine()  # reference: the night simply never had that event
        ref_ans = {e["seq"]: await ref.handle(json.dumps(e).encode()) for e in kept}
        eng = new_engine()
        await eng.handle(json.dumps(events[0]).encode())
        got = dict(zip([e["seq"] for e in kept[1:]],
                       await asyncio.gather(*(eng.handle(json.dumps(e).encode()) for e in kept[1:]))))
        for seq, r in got.items():
            assert r == ref_ans[seq], (seq, r, ref_ans[seq])
        assert await eng.handle(json.dumps(dropped).encode()) == (409, {"error": "STALE_SEQ"})
    asyncio.run(go())


def test_many_chaotic_nights_concurrently_on_one_engine():
    """Isolation + concurrency: 12 nights interleaved on one engine, each with
    shuffled/duplicated waves, must answer exactly like 12 isolated in-order runs."""
    async def go():
        nights = []
        for k in range(12):
            rng = random.Random(1000 + k)
            nights.append(materialise(new_engine(), f"S-par-{k}", gen_night(rng, 35), capacity=2, gap_ms=1500))
        refs = [await play_in_order(ev) for ev in nights]
        shared = new_engine()
        outs = await asyncio.gather(*(play_chaos(ev, random.Random(k), eng=shared) for k, ev in enumerate(nights)))
        for k, ((got, dups), ref) in enumerate(zip(outs, refs)):
            assert got == ref, f"night {k} diverged"
            for seq, r in dups:
                assert r == ref[seq], f"night {k} duplicate seq {seq}"
            assert not ledger_oracle(nights[k], ref)
    asyncio.run(go())


def test_minimiser_shrinks_a_planted_failure():
    rng = random.Random(3)
    events = materialise(new_engine(), "S-min", gen_night(rng, 40), capacity=3, gap_ms=1500)

    def fails(evs):  # "bug" needs a LOGIN followed later by a CARD_TXN
        types = [e["type"] for e in evs]
        return "LOGIN" in types and "CARD_TXN" in types[types.index("LOGIN"):]
    assert fails(events)
    small = minimise(events, fails)
    assert fails(small) and len(small) == 3, [e["type"] for e in small]
    assert [e["seq"] for e in small] == [1, 2, 3]
