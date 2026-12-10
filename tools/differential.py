"""Neutral differential test of deployed services on rule wordings they were not
tuned on.  For each hard rule text (tests/golden_rules.json + tests/paraphrases.json)
a random night is generated; a reference engine runs it offline with the KNOWN
correct compiled rule, and every service must reproduce every graded field.

    python tools/differential.py https://a.example https://b.example [--events 40]
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import random
import sys
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
for _k in list(os.environ):  # the reference must never call an LLM
    if "API_KEY" in _k:
        del os.environ[_k]

import httpx  # noqa: E402

from nightwatch.service import NightWatch  # noqa: E402
from tests.test_chaos import ACCOUNTS, gen_night, ts  # noqa: E402

GRADED = ("decision", "reason_codes", "matched_rules", "actions", "balance_after", "facts")


def cases() -> list[tuple[str, str, dict]]:
    out = [(c["id"], c["text"], c["expected"]) for c in json.loads((ROOT / "tests/golden_rules.json").read_text("utf-8"))]
    for g in json.loads((ROOT / "tests/paraphrases.json").read_text("utf-8")):
        for i, t in enumerate(g["texts"]):
            out.append((f"{g['group']}#{i}", t, g["expected"]))
    return out


def night(sid: str, text: str, rng: random.Random, n: int) -> list[dict]:
    accounts = [{"account_id": a, "customer_id": c, "balance": b} for a, (c, b) in ACCOUNTS.items()]
    rules = {"version": "D1", "default": {"decision": "APPROVE", "reason": "NONE"},
             "rules": [{"id": "R-1", "priority": 1, "enabled": True, "text": text}]}
    evs = [{"session_id": sid, "seq": 1, "type": "SESSION_START", "ts": ts(0), "received_at": ts(0),
            "config": {"night_start": ts(0), "night_end": ts(0, 4), "hold_capacity_per_hour": 50,
                       "gap_timeout_ms": 1500, "accounts": accounts, "rules": rules}}]
    for e in gen_night(rng, n):
        if e.get("type") == "RULES_UPDATE":
            continue
        body = {k: v for k, v in e.items() if k != "_minute"}
        i = len(evs)
        t = ts(1 + e["_minute"]).replace(":00+06:00", f":{min(59, i % 60):02d}+06:00")
        evs.append({"session_id": sid, "seq": i + 1, "ts": t, "received_at": t, **body})
    return evs


async def reference(events: list[dict], text: str, compiled: dict) -> list[tuple[int, dict]]:
    eng = NightWatch()
    eng.compiler.seed(text, compiled)
    return [await eng.handle(json.dumps(e).encode()) for e in events]


async def service(http: httpx.AsyncClient, events: list[dict]) -> list[tuple[int, dict]]:
    out = []
    for e in events:
        try:
            r = await http.post("/decide", content=json.dumps(e).encode(), headers={"content-type": "application/json"})
            out.append((r.status_code, r.json()))
        except Exception as ex:  # noqa: BLE001
            out.append((0, {"error": repr(ex)}))
    return out


def score(ref: list, got: list) -> tuple[int, int, list[str]]:
    ok = total = 0
    diffs = []
    for (rs, rb), (gs, gb) in zip(ref, got):
        total += 1
        ok += rs == gs
        if rs != gs:
            diffs.append(f"status {rs}!={gs} {gb}")
            continue
        for k in GRADED:
            if k not in rb:
                continue
            total += 1
            if k == "facts":
                same = all(k2 in (gb.get("facts") or {}) and gb["facts"][k2] == v and type(gb["facts"][k2]) is type(v)
                           for k2, v in rb["facts"].items()) and set(rb["facts"]) == set(gb.get("facts") or {})
            else:
                same = gb.get(k) == rb[k]
            ok += same
            if not same:
                diffs.append(f"{k}: ref={rb[k]!r} got={gb.get(k)!r}")
    return ok, total, diffs


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("urls", nargs="+")
    ap.add_argument("--events", type=int, default=40)
    ap.add_argument("--seed", type=int, default=2027)
    ap.add_argument("--parallel", type=int, default=6)
    a = ap.parse_args()
    tag = uuid.uuid4().hex[:6]
    clients = [httpx.AsyncClient(base_url=u, timeout=15) for u in a.urls]
    totals = {u: [0, 0] for u in a.urls}
    per_case: dict[str, dict[str, tuple]] = {}
    gate = asyncio.Semaphore(a.parallel)

    async def run(cid: str, text: str, compiled: dict) -> None:
        async with gate:
            rng = random.Random(f"{a.seed}-{cid}")
            base = night(f"S-DIFF-{tag}-{cid}", text, rng, a.events)
            ref = await reference(base, text, compiled)
            for u, http in zip(a.urls, clients):
                evs = [dict(e, session_id=e["session_id"] + "-" + str(a.urls.index(u))) for e in base]
                got = await service(http, evs)
                ok, tot, diffs = score(ref, got)
                totals[u][0] += ok
                totals[u][1] += tot
                per_case.setdefault(cid, {})[u] = (ok, tot, diffs[:3])

    await asyncio.gather(*(run(*c) for c in cases()))
    for cid in sorted(per_case):
        row = per_case[cid]
        if any(ok != tot for ok, tot, _ in row.values()):
            print(cid)
            for i, u in enumerate(a.urls):
                ok, tot, diffs = row[u]
                print(f"   [{i}] {ok}/{tot}" + ("" if ok == tot else "  " + " | ".join(d[:160] for d in diffs)))
    print()
    for i, u in enumerate(a.urls):
        ok, tot = totals[u]
        perfect = sum(1 for r in per_case.values() if r[u][0] == r[u][1])
        print(f"[{i}] {u}: {ok}/{tot} checks ({100*ok/tot:.1f}%), {perfect}/{len(per_case)} rule texts fully correct")


if __name__ == "__main__":
    asyncio.run(main())
