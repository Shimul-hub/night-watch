"""Compile the golden set the way production does (rulesets of N rules, batched,
rate-limit aware) and report accuracy, latency and compiler stats.

    python tools/bench_batch.py tests/golden_rules.json [--size 4] [--models groq:...]
"""
import argparse, asyncio, json, os, sys, tempfile, time
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ["NW_CACHE_PATH"] = str(Path(tempfile.gettempdir()) / "nw_bench_cache.json")
from nightwatch.env import load_env
load_env()
from nightwatch.rules import compiler as C
C.CACHE_PATH = Path(os.environ["NW_CACHE_PATH"])


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("file"); ap.add_argument("--size", type=int, default=4); ap.add_argument("--models")
    a = ap.parse_args()
    cases = json.loads(Path(a.file).read_text(encoding="utf-8"))
    comp = C.RuleCompiler(models=a.models.split(",") if a.models else None)
    comp._cache.clear()
    right = 0
    for i in range(0, len(cases), a.size):
        chunk = cases[i:i + a.size]
        raw = {"version": f"B{i}", "default": {"decision": "APPROVE", "reason": "NONE"},
               "rules": [{"id": c["id"], "priority": n, "enabled": True, "text": c["text"]} for n, c in enumerate(chunk)]}
        t0 = time.perf_counter()
        try:
            rs = await comp.compile_ruleset(raw)
        except Exception as e:
            print(f"ruleset {i}: FAILED {e!r:.200}"); continue
        got = {r.id: r for r in rs.rules}
        ok = 0
        for c in chunk:
            r = got.get(c["id"])
            exp = C.canonical_key(C.clean_rule(c["expected"]))
            have = C.canonical_key({"when": r.when, "decision": r.decision, "reason": r.reason, "freeze": r.freeze, "stop": r.stop}) if r else None
            if have == exp:
                ok += 1
            else:
                print(f"  MISS {c['id']}: {have}")
        right += ok
        print(f"ruleset {i // a.size}: {ok}/{len(chunk)} in {time.perf_counter() - t0:.1f}s")
    print(f"ACCURACY {right}/{len(cases)}  models={comp.models} strategy={comp.strategy} stats={comp.stats}")
    await comp.aclose()

asyncio.run(main())
