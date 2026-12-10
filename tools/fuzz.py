"""Robustness fuzzer: thousands of mutated / malformed events must never give a
500 or an exception.   python tools/fuzz.py   (offline, no LLM)"""
import asyncio, json, random, copy, sys, os
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
for k in list(os.environ):
    if 'API_KEY' in k: del os.environ[k]
from nightwatch.service import NightWatch
from collections import Counter
suite = json.load(open(str(Path(__file__).resolve().parents[1] / 'nights' / 'monster_suite.json'), encoding='utf-8'))
events = [d['event'] for n in suite['nights'] for d in n['deliveries']]
JUNK = [None, True, False, 0, -1, 1.5, 1e309 if False else 10**30, "", "x", [], {}, "2026-13-45T99:00:00+06:00", "NaN", float('nan')]
def mutate(ev, r):
    ev = copy.deepcopy(ev)
    paths = []
    def walk(o, p):
        if isinstance(o, dict):
            for k, v in o.items(): paths.append(p + [k]); walk(v, p + [k])
        elif isinstance(o, list):
            for i, v in enumerate(o): paths.append(p + [i]); walk(v, p + [i])
    walk(ev, [])
    for _ in range(r.randint(1, 3)):
        if not paths: break
        p = r.choice(paths); parent = ev
        try:
            for k in p[:-1]: parent = parent[k]
            if r.random() < 0.3 and isinstance(parent, dict): parent.pop(p[-1], None)
            else: parent[p[-1]] = copy.deepcopy(r.choice(JUNK))
        except Exception: pass
    if r.random() < 0.1 and isinstance(ev, dict): ev['extra_field'] = 1
    return ev
async def main():
    r = random.Random(7); codes = Counter(); bad = []
    eng = NightWatch()
    raws = [b'[' * 100000, b'{"a":' * 50000, b'{"amount": NaN}', b'{"x": Infinity}', b'', b'{', b'null', b'[]', b'"x"', b'123', b'{"seq":1}', '{"a":"\ud800"}'.encode('utf-8','surrogatepass'), b'\xff\xfe', b'{"session_id":"S","seq":1e400}']
    for raw in raws:
        try:
            st, body = await eng.handle(raw); codes[(st, body.get('error'))] += 1
        except Exception as e: bad.append(('raw', raw, repr(e)))
    for i in range(int(os.getenv('FUZZ_N', '6000'))):
        ev = mutate(r.choice(events), r)
        if isinstance(ev, dict) and 'session_id' in ev and isinstance(ev['session_id'], str): ev['session_id'] += f"-f{i%50}"
        try:
            raw = json.dumps(ev, allow_nan=True).encode()
            st, body = await asyncio.wait_for(eng.handle(raw), 10)
            codes[(st, body.get('error') or body.get('decision'))] += 1
            if st >= 500: bad.append((ev, st, body))
            json.dumps(body, allow_nan=False)
        except Exception as e:
            bad.append((ev, 'EXC', repr(e)))
    print(sorted(codes.items(), key=lambda x: -x[1])[:25])
    print('BAD', len(bad))
    kinds = Counter()
    for ev, st, info in bad:
        kinds[(str(st), str(info)[:150])] += 1
    for k, v in kinds.most_common(20):
        print(v, k)
    for ev, st, info in bad[:3]:
        print(json.dumps([ev, st, info], default=str)[:900])
asyncio.run(main())
