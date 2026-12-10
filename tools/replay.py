"""Replay a Night file (nights/Night_Watch_Night_0.json format) against the service and
score every check the way the grader does (status/error, decision,
reason_codes, matched_rules, actions, balance_after, each fact).

    python tools/replay.py nights/Night_Watch_Night_0.json                  # in-process
    python tools/replay.py nights/Night_Watch_Night_0.json --url https://x  # deployed
    python tools/replay.py night.json --sessions 20                  # 20 copies in parallel (isolation/concurrency)
"""
from __future__ import annotations

import argparse
import asyncio
import copy
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import httpx  # noqa: E402

GRADED = ("decision", "reason_codes", "matched_rules", "actions", "balance_after")


def checks(expected_status: int, expected: dict, status: int, got: dict | None) -> list[tuple[str, bool, object, object]]:
    out = []
    got = got if isinstance(got, dict) else {}
    if expected_status != 200 or "error" in expected:
        out.append(("status", status == expected_status, expected_status, status))
        out.append(("error", got.get("error") == expected.get("error"), expected.get("error"), got.get("error")))
        return out
    out.append(("status", status == 200, 200, status))
    for k in GRADED:
        if k in expected or k == "balance_after" and expected.get(k) is not None:
            out.append((k, got.get(k) == expected.get(k), expected.get(k), got.get(k)))
    for fk, fv in (expected.get("facts") or {}).items():
        gv = (got.get("facts") or {}).get(fk)
        same = gv == fv and type(gv) is type(fv)
        out.append((f"facts.{fk}", same, fv, gv))
    return out


class Client:
    def __init__(self, url: str | None, seed: str | None = None):
        self.url = url
        if url:
            self.http = httpx.AsyncClient(base_url=url, timeout=10, limits=httpx.Limits(max_connections=None, max_keepalive_connections=200))
        else:
            from nightwatch.env import load_env
            load_env(ROOT / ".env")
            from nightwatch.service import NightWatch
            self.engine = NightWatch()
            if seed:  # pre-compiled rules (offline testing of the engine itself)
                for case in json.loads(Path(seed).read_text(encoding="utf-8")):
                    self.engine.compiler.seed(case["text"], case["expected"])

    async def send(self, event: dict) -> tuple[int, dict, float]:
        t0 = time.perf_counter()
        raw = json.dumps(event).encode()
        if self.url:
            r = await self.http.post("/decide", content=raw, headers={"content-type": "application/json"})
            try:
                body = r.json()
            except ValueError:
                body = {}
            return r.status_code, body, time.perf_counter() - t0
        status, body = await self.engine.handle(raw)
        return status, body, time.perf_counter() - t0


async def run_night(client: Client, night: dict, sid_suffix: str = "", verbose: bool = True) -> tuple[int, int]:
    deliveries = copy.deepcopy(night["deliveries"])
    for d in deliveries:
        d["event"]["session_id"] += sid_suffix
    waves = night.get("waves", [])
    results: dict[int, tuple] = {}
    t_start = time.perf_counter()

    async def deliver(idx: int, delay: float = 0.0):
        if delay:
            await asyncio.sleep(delay)
        d = deliveries[idx]
        if "delivery_delay_ms" in d:  # local-runner extension: absolute send time from night start
            await asyncio.sleep(max(0.0, t_start + d["delivery_delay_ms"] / 1000 - time.perf_counter()))
        results[idx] = await client.send(d["event"])

    i = 0
    while i < len(deliveries):
        d = deliveries[i]
        if d.get("wave", "seq") == "seq":
            await deliver(i)
            i += 1
            continue
        # a wave block: all consecutive deliveries of the same block go out together
        j = i
        while j < len(deliveries) and deliveries[j].get("wave") == d["wave"] and deliveries[j].get("block") == d.get("block"):
            j += 1
        idxs = list(range(i, j))
        order = None
        block = d.get("block")
        if isinstance(block, int) and block < len(waves):
            order = waves[block].get("order")
        if order:
            by_seq = {deliveries[k]["event"]["seq"]: k for k in idxs}
            idxs = [by_seq[s] for s in order if s in by_seq] + [k for k in idxs if deliveries[k]["event"]["seq"] not in order]
        await asyncio.gather(*(deliver(k, n * 0.03) for n, k in enumerate(idxs)))
        i = j

    passed = total = 0
    for idx, d in enumerate(deliveries):
        status, body, dt = results[idx]
        cs = checks(d.get("status", 200), d["body"], status, body)
        ok = sum(c[1] for c in cs)
        passed += ok
        total += len(cs)
        if verbose:
            mark = "OK " if ok == len(cs) else "BAD"
            print(f"  {mark} seq={d['event']['seq']:<3} {d['event']['type']:<15} {dt*1000:7.1f} ms  {status} {body.get('decision', body.get('error'))}")
            for name, good, exp, got in cs:
                if not good:
                    print(f"        {name}: expected {exp!r} got {got!r}")
    return passed, total


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("night", nargs="+")
    ap.add_argument("--url")
    ap.add_argument("--sessions", type=int, default=1)
    ap.add_argument("--seed", help="golden rules file to pre-seed the compiler cache")
    a = ap.parse_args()
    client = Client(a.url, a.seed)
    grand_p = grand_t = 0
    failed_nights: list[str] = []

    async def one(night: dict) -> tuple[int, int]:
        runs = await asyncio.gather(*(run_night(client, night, f"" if k == 0 else f"#{k}", verbose=(k == 0))
                                      for k in range(a.sessions)))
        return sum(r[0] for r in runs), sum(r[1] for r in runs)

    for path in a.night:
        doc = json.loads(Path(path).read_text(encoding="utf-8"))
        nights = doc["nights"] if "nights" in doc else [doc]   # suite file or a single night
        groups: dict[str, list[dict]] = {}
        for n in nights:  # nights sharing a parallel_group run concurrently
            g = (n.get("test_meta") or {}).get("parallel_group") or n.get("night")
            groups.setdefault(g, []).append(n)
        for g, members in groups.items():
            for n in members:
                print(f"night {n.get('night')} ({path}) {(n.get('test_meta') or {}).get('name', '')}")
            res = await asyncio.gather(*(one(n) for n in members))
            for n, (p, t) in zip(members, res):
                grand_p += p
                grand_t += t
                print(f"  => {n.get('night')}: {p}/{t} checks passed")
                if p != t:
                    failed_nights.append(n.get("night"))
    print(f"TOTAL {grand_p}/{grand_t}" + (f"  failing nights: {failed_nights}" if failed_nights else ""))


if __name__ == "__main__":
    asyncio.run(main())
