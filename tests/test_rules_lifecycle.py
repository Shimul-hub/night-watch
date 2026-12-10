"""Ruleset lifecycle under compiler failure / slowness (Rule Language §1.8)."""
from __future__ import annotations

import asyncio
import os

os.environ["OPENROUTER_API_KEY"] = ""

from nightwatch.rules.compiler import CompileError  # noqa: E402
from nightwatch.service import NightWatch  # noqa: E402

from .test_engine import Night  # noqa: E402

HOLD_ALL = {"when": {"all": []}, "decision": "HOLD", "reason": "NONE", "freeze": False, "stop": False}
DECLINE_ALL = {"when": {"all": []}, "decision": "DECLINE", "reason": "MULE_ACTIVITY", "freeze": False, "stop": False}


def engine_with(behaviour: dict[str, object]) -> NightWatch:
    """behaviour: text -> compiled dict | Exception | ('slow', seconds, compiled)."""
    e = NightWatch()

    async def fake(text: str) -> dict:
        b = behaviour[text]
        if isinstance(b, Exception):
            raise b
        if isinstance(b, tuple):
            await asyncio.sleep(b[1])
            return b[2]
        return b
    e.compiler.compile_text = fake  # type: ignore[method-assign]
    return e


def rs(version: str, *texts: str) -> dict:
    return {"version": version, "default": {"decision": "APPROVE", "reason": "NONE"},
            "rules": [{"id": f"R-{i}", "priority": i, "enabled": True, "text": t} for i, t in enumerate(texts)]}


def test_failed_session_start_runs_on_default():
    async def go():
        e = engine_with({"broken": CompileError("nope")})
        n = Night(e, "S-1")
        start = n.start()
        start["config"]["rules"] = rs("R-1", "broken")
        assert (await n.send(start))[1]["decision"] == "ACK"
        _, b = await n.send(n.transfer(1, 100))
        assert b["decision"] == "APPROVE" and b["matched_rules"] == [] and b["facts"] == {}
    asyncio.run(go())


def test_failed_update_keeps_previous_ruleset():
    async def go():
        e = engine_with({"hold": HOLD_ALL, "broken": CompileError("nope")})
        n = Night(e, "S-2")
        start = n.start()
        start["config"]["rules"] = rs("R-1", "hold")
        await n.send(start)
        assert (await n.send(n.ev("RULES_UPDATE", 1, rules=rs("R-2", "broken"))))[1]["decision"] == "ACK"
        _, b = await n.send(n.transfer(2, 100))
        assert b["decision"] == "HOLD" and b["matched_rules"] == ["R-0"]
    asyncio.run(go())


def test_slow_update_waits_within_budget_then_applies():
    async def go():
        e = engine_with({"hold": HOLD_ALL, "decline": ("slow", 0.5, DECLINE_ALL)})
        n = Night(e, "S-3")
        start = n.start()
        start["config"]["rules"] = rs("R-1", "hold")
        await n.send(start)
        await n.send(n.ev("RULES_UPDATE", 1, rules=rs("R-2", "decline")))
        _, b = await n.send(n.transfer(2, 100))   # waits for the new rules
        assert b["decision"] == "DECLINE"
    asyncio.run(go())


def test_partial_ruleset_keeps_rules_that_compiled():
    async def go():
        e = engine_with({"hold": HOLD_ALL, "broken": CompileError("nope")})
        n = Night(e, "S-4")
        start = n.start()
        start["config"]["rules"] = rs("R-1", "broken", "hold")
        await n.send(start)
        _, b = await n.send(n.transfer(1, 100))
        assert b["decision"] == "HOLD" and b["matched_rules"] == ["R-1"]
    asyncio.run(go())


def test_disabled_rules_are_skipped_and_not_compiled():
    async def go():
        e = engine_with({"hold": HOLD_ALL})  # "never" would raise KeyError if compiled
        n = Night(e, "S-5")
        start = n.start()
        start["config"]["rules"] = rs("R-1", "hold")
        start["config"]["rules"]["rules"].append({"id": "R-9", "priority": 0, "enabled": False, "text": "never"})
        await n.send(start)
        _, b = await n.send(n.transfer(1, 100))
        assert b["matched_rules"] == ["R-0"]
    asyncio.run(go())


def test_inclusion_repair_only_on_clear_cue():
    from nightwatch.rules.compiler import repair_inclusion
    r = {"when": {"fact": "f.senders_to_cp_60m", "op": "gte", "value": 4}, "decision": "HOLD",
         "reason": "MULE_ACTIVITY", "freeze": False, "stop": False}
    fixed = repair_inclusion(r, "... in the 60 minutes before this event, not counting this transfer, is at least 4 ...")
    assert fixed["when"]["fact"] == "f.payers_60m"
    assert repair_inclusion(r, "... counting this transfer too ...")["when"]["fact"] == "f.senders_to_cp_60m"
    assert repair_inclusion(r, "no cue at all")["when"]["fact"] == "f.senders_to_cp_60m"
    back = dict(r, when={"not": {"fact": "f.payers_60m", "op": "gte", "value": 4}})
    assert repair_inclusion(back, "counting this one too")["when"]["not"]["fact"] == "f.senders_to_cp_60m"


def test_inclusion_repair_earlier_transfers_cue():
    from nightwatch.rules.compiler import repair_inclusion
    r = {"when": {"fact": "f.senders_to_cp_60m", "op": "gte", "value": 1}, "decision": "DECLINE",
         "reason": "MULE_ACTIVITY", "freeze": False, "stop": False}
    text = "If the number of different source accounts among earlier transfers to this same payee in the 60 minutes before this event is 1 or more, decline it"
    assert repair_inclusion(r, text)["when"]["fact"] == "f.payers_60m"
