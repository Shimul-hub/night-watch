"""Benchmark candidate LLMs on rule texts: latency + agreement with the expected compile."""
import asyncio, json, sys, time
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from nightwatch.env import load_env
load_env()
from nightwatch.rules.compiler import RuleCompiler, canonical_key, clean_rule
from nightwatch.rules.prompt import user_prompt

CASES = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
MODELS = sys.argv[2].split(",")

async def main():
    c = RuleCompiler(models=MODELS)
    for m in MODELS:
        ok = 0; times = []
        async def one(case):
            t0 = time.perf_counter()
            try:
                got = clean_rule(await c._ask(m, user_prompt(case["text"])))
            except Exception as e:
                return False, time.perf_counter()-t0, repr(e)[:200]
            good = canonical_key(got) == canonical_key(clean_rule(case["expected"]))
            return good, time.perf_counter()-t0, None if good else json.dumps(got)
        res = await asyncio.gather(*(one(k) for k in CASES))
        for case,(good,dt,err) in zip(CASES,res):
            times.append(dt); ok += good
            if not good: print(f"  [{m}] MISS {case['id']}: {err}")
        print(f"{m}: {ok}/{len(CASES)} correct, max {max(times):.1f}s, avg {sum(times)/len(times):.1f}s", flush=True)
    await c.aclose()
asyncio.run(main())
