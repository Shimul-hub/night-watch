"""Paraphrase robustness: every wording of a rule must compile to the same
(canonical) rule, and that rule must be the expected one.

    python tools/paraphrase_check.py tests/paraphrases.json                 # full ensemble
    python tools/paraphrase_check.py tests/paraphrases.json --models a,b    # specific models
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import os  # noqa: E402

os.environ["NW_CACHE_PATH"] = str(Path(tempfile.gettempdir()) / "nw_paraphrase_cache.json")
from nightwatch.env import load_env  # noqa: E402

load_env()
from nightwatch.rules import compiler as C  # noqa: E402

C.CACHE_PATH = Path(os.environ["NW_CACHE_PATH"])


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("file")
    ap.add_argument("--models")
    a = ap.parse_args()
    groups = json.loads(Path(a.file).read_text(encoding="utf-8"))
    comp = C.RuleCompiler(models=a.models.split(",") if a.models else None)
    comp._cache.clear()
    total = right = consistent = 0
    for g in groups:
        exp = C.canonical_key(C.clean_rule(g["expected"]))
        results = await asyncio.gather(*(comp.compile_text(t) for t in g["texts"]), return_exceptions=True)
        keys = []
        for t, r in zip(g["texts"], results):
            total += 1
            if isinstance(r, Exception):
                print(f"  [{g['group']}] ERROR {r!r:.200}")
                keys.append(None)
                continue
            k = C.canonical_key(r)
            keys.append(k)
            if k == exp:
                right += 1
            else:
                print(f"  [{g['group']}] WRONG: {t[:90]}...\n      got {json.dumps(r, ensure_ascii=False)}")
        same = len(set(keys)) == 1 and keys[0] is not None
        consistent += same
        print(f"{g['group']}: {'consistent' if same else 'INCONSISTENT'} ({len(g['texts'])} wordings)")
    print(f"accuracy {right}/{total}, consistent groups {consistent}/{len(groups)}, compiler stats {comp.stats}")
    await comp.aclose()


if __name__ == "__main__":
    asyncio.run(main())
