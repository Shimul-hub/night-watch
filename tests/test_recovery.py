"""Crash-recovery: kill the engine mid-night, rebuild from the journal, finish
the night, and require answers identical to an uninterrupted run."""
from __future__ import annotations

import asyncio
import json
import os
import random
import tempfile
from pathlib import Path

os.environ["OPENROUTER_API_KEY"] = ""

from nightwatch.journal import Journal  # noqa: E402
from nightwatch.service import NightWatch  # noqa: E402

from .test_chaos import RULES, RULES_V2, gen_night, materialise, new_engine, play_in_order  # noqa: E402


def engine_with_journal(path: Path) -> NightWatch:
    eng = NightWatch(journal=Journal(path))
    for text, compiled, _ in RULES + RULES_V2:
        eng.compiler.seed(text, compiled)
    return eng


def test_crash_mid_night_recovers_exactly():
    async def go():
        with tempfile.TemporaryDirectory() as d:
            for seed in range(8):
                path = Path(d) / f"j{seed}.jsonl"
                nights = [materialise(new_engine(), f"S-rec-{seed}-{k}", gen_night(random.Random(seed * 10 + k), 30),
                                      capacity=2, gap_ms=200) for k in range(3)]
                refs = [await play_in_order(ev) for ev in nights]
                cut = random.Random(seed).randint(3, 25)

                first = engine_with_journal(path)
                for ev in nights:
                    for e in ev[:cut]:
                        await first.handle(json.dumps(e).encode())
                first.journal.close()
                del first  # "crash": all in-memory state is gone

                second = engine_with_journal(path)
                replayed = await second.recover()
                assert replayed == 3 * cut
                for k, ev in enumerate(nights):
                    # duplicates of pre-crash events get the original answers
                    for e in ev[:cut]:
                        assert await second.handle(json.dumps(e).encode()) == refs[k][e["seq"]]
                    for e in ev[cut:]:
                        got = await second.handle(json.dumps(e).encode())
                        assert got == refs[k][e["seq"]], (seed, k, e["seq"], got, refs[k][e["seq"]])
                second.journal.close()
    asyncio.run(go())


def test_given_up_seq_survives_restart():
    async def go():
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "j.jsonl"
            ev = materialise(new_engine(), "S-gap", gen_night(random.Random(5), 8), capacity=2, gap_ms=100)
            first = engine_with_journal(path)
            await first.handle(json.dumps(ev[0]).encode())
            await first.handle(json.dumps(ev[2]).encode())   # seq 2 lost -> given up after 100 ms
            first.journal.close()
            second = engine_with_journal(path)
            await second.recover()
            assert await second.handle(json.dumps(ev[1]).encode()) == (409, {"error": "STALE_SEQ"})
            st, _ = await second.handle(json.dumps(ev[3]).encode())
            assert st == 200
            second.journal.close()
    asyncio.run(go())


def test_torn_last_line_is_ignored():
    async def go():
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "j.jsonl"
            ev = materialise(new_engine(), "S-torn", gen_night(random.Random(9), 5), capacity=2, gap_ms=100)
            first = engine_with_journal(path)
            for e in ev[:3]:
                await first.handle(json.dumps(e).encode())
            first.journal.close()
            with open(path, "a", encoding="utf-8") as fh:
                fh.write('{"k":"a","sid":"S-torn","seq":4,"ev":{')  # crash mid-write
            second = engine_with_journal(path)
            assert await second.recover() == 3
            for e in ev[3:5]:  # new records after the torn line must stay readable
                await second.handle(json.dumps(e).encode())
            second.journal.close()
            third = engine_with_journal(path)
            assert await third.recover() == 5
            third.journal.close()
    asyncio.run(go())
