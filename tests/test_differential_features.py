"""Differential + temporal-boundary testing of every feature and built-in fact.

Random histories are packed around every window edge (exactly W minutes before,
and W minutes + 1 s before) with keys that sometimes match, sometimes differ and
sometimes are absent, then the engine's FactContext is compared value-by-value
and TYPE-by-type with the independent reference implementation.
"""
from __future__ import annotations

import random
from datetime import datetime

from nightwatch.facts import FactContext, HistEvent
from nightwatch.keywords import BUILTIN_FACTS, FEATURE_SPECS
from nightwatch.timeutil import DHAKA

from .reference_features import reference

T0 = int(datetime(2026, 12, 10, 23, 59, 0, tzinfo=DHAKA).timestamp())
WINDOWS = (5, 10, 15, 20, 25, 30, 45, 60, 90, 120)
TYPES = ["TRANSFER", "MFS_CASHOUT", "CARD_TXN", "BILL_PAY", "LOGIN", "SIM_SWAP", "DEVICE_CHANGE",
         "PASSWORD_RESET", "BENEFICIARY_ADD", "SALARY_CREDIT", "REMITTANCE_IN", "RULES_UPDATE"]


def make_event(rng: random.Random, etype: str) -> dict:
    cust = {"id": rng.choice(["C-1", "C-2"]), "home_geo": "Dhaka",
            "avg_monthly_out": rng.choice([0, 15000, 30000])}
    acct = {"C-1": "A-1", "C-2": "A-2"}[cust["id"]]
    e: dict = {"type": etype}
    if etype == "RULES_UPDATE":
        return e
    e["customer"] = cust
    amount = rng.choice([1, 100, 101, 9999, 10000, 25000])
    if etype in ("TRANSFER", "MFS_CASHOUT", "CARD_TXN", "BILL_PAY", "SALARY_CREDIT", "REMITTANCE_IN"):
        e["account_id"] = acct
        e["amount"] = amount
    if etype == "TRANSFER":
        e.update(device_id=rng.choice(["D-1", "D-2"]), geo=rng.choice(["Dhaka", "Khulna"]), rail="NPSB",
                 counterparty={"account_id": rng.choice(["X-1", "X-2"]), "bank": "B", "name": "N",
                               "first_seen": rng.choice([None, "2026-12-01", "2025-01-31"])})
        if rng.random() < 0.6:
            e["memo"] = rng.choice(["rent", None, "", "invest bonus"])
    elif etype == "MFS_CASHOUT":
        e.update(agent_id=rng.choice(["G-1", "G-2", "G-3"]), geo="Dhaka")
        if rng.random() < 0.3:
            e["device_id"] = rng.choice(["D-1", "D-2"])  # unusual but legal extra field
        if rng.random() < 0.5:
            e["memo"] = rng.choice(["cash", None])
    elif etype == "CARD_TXN":
        e.update(card_id=rng.choice(["K-1", "K-2"]), merchant={"id": "M", "category": "G", "country": "BD"},
                 entry_mode="POS")
    elif etype == "BILL_PAY":
        e["biller_category"] = "ELECTRICITY"
    elif etype == "LOGIN":
        e.update(device_id=rng.choice(["D-1", "D-2", "D-3"]), geo="Dhaka", success=rng.random() < 0.5)
    elif etype == "DEVICE_CHANGE":
        e.update(old_device_id="D-1", new_device_id=rng.choice(["D-2", "D-3"]))
    elif etype == "PASSWORD_RESET":
        e.update(device_id="D-1", method=rng.choice(["SMS_OTP", "CALL_CENTER"]))
    elif etype == "BENEFICIARY_ADD":
        e["beneficiary"] = {"account_id": rng.choice(["X-1", "X-2"]), "bank": "B", "name": "N"}
    return e


def make_history(rng: random.Random, n: int) -> list[tuple[int, dict]]:
    times = set()
    for W in WINDOWS:
        times.add(T0 - W * 60)        # exactly on the window edge: inside
        times.add(T0 - W * 60 - 1)    # one second earlier: outside
        times.add(T0 - W * 60 + 1)
    while len(times) < n:
        times.add(T0 - rng.randint(1, 150 * 60))
    times.discard(T0)
    return [(te, make_event(rng, rng.choice(TYPES))) for te in sorted(times)]


def test_every_feature_matches_reference_at_window_edges():
    names = sorted(FEATURE_SPECS) + sorted(BUILTIN_FACTS)
    mismatches = []
    checked = 0
    for seed in range(400):
        rng = random.Random(seed)
        hist = make_history(rng, rng.randint(30, 60))
        cur = make_event(rng, rng.choice(["TRANSFER", "MFS_CASHOUT", "CARD_TXN", "BILL_PAY", "LOGIN"]))
        fraud = {"X-1"} if rng.random() < 0.5 else set()
        dt = datetime.fromtimestamp(T0, DHAKA)
        available = rng.randint(0, 50000)
        history = [HistEvent(seq=i + 2, type=e["type"], t=te, event=e) for i, (te, e) in enumerate(hist)]
        ctx = FactContext(cur, T0, dt, history, available, fraud)
        ref = reference(hist, cur, T0, available, fraud, dt.hour, dt.date())
        for name in names:
            got, exp = ctx.get(name), ref[name]
            checked += 1
            if got != exp or type(got) is not type(exp):
                mismatches.append((seed, cur["type"], name, exp, got))
    assert not mismatches, f"{len(mismatches)} mismatches of {checked}: {mismatches[:10]}"
    assert checked > 10000


def test_current_event_inclusion_flags():
    """The four features whose definition says 'the current event also counts'."""
    inc = {n for n, s in FEATURE_SPECS.items() if s["inc"]}
    assert inc == {"f.agents_90m", "f.card_max_120m", "f.cp_senders_30m", "f.out_sum_30m_inc",
                   "f.senders_15m", "f.senders_to_cp_60m"}
