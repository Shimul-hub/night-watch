"""An independent, deliberately naive reference implementation of every feature
and built-in fact, written straight from the keyword table text (Rule Language
§2).  It shares NO code with nightwatch/facts.py or keywords.FEATURE_SPECS, so
differential testing against it catches implementation bugs in either.
"""
from __future__ import annotations

OUT4 = {"TRANSFER", "MFS_CASHOUT", "CARD_TXN", "BILL_PAY"}


def g(ev, path):
    cur = ev
    for p in path.split("."):
        if not isinstance(cur, dict) or p not in cur:
            return None
        cur = cur[p]
    return cur


def tk(v):  # typed identity
    return (type(v).__name__ if not isinstance(v, bool) else "bool", v)


def reference(hist: list[tuple[int, dict]], cur: dict, t: int, available: int | None,
              fraud_payees: set, ts_hour: int, ts_date) -> dict:
    """hist: [(epoch_seconds, event)] in seq order, all strictly earlier than t."""
    R: dict = {}

    def window(W):
        return [(te, e) for te, e in hist if t - W * 60 <= te <= t]

    def keyed(items, path):
        kv = g(cur, path)
        if kv is None:
            return None
        return [(te, e) for te, e in items if g(e, path) is not None and tk(g(e, path)) == tk(kv)]

    def count(W, types, path, cond=lambda e: True):
        items = keyed(window(W), path)
        if items is None:
            return None
        return sum(1 for _, e in items if e["type"] in types and cond(e))

    def distinct(W, types, path, field, inc):
        items = keyed(window(W), path)
        if items is None:
            return None
        vals = {tk(g(e, field)) for _, e in items if e["type"] in types and g(e, field) is not None}
        if inc and cur["type"] in types and g(cur, field) is not None:
            vals.add(tk(g(cur, field)))
        return len(vals)

    def amounts(W, types, path, inc, cond=lambda e: True):
        items = keyed(window(W), path)
        if items is None:
            return None
        xs = [e["amount"] for _, e in items if e["type"] in types and cond(e) and isinstance(e.get("amount"), int)]
        if inc and cur["type"] in types and cond(cur) and isinstance(cur.get("amount"), int):
            xs.append(cur["amount"])
        return xs

    def latest(types, path, cond=lambda e: True):
        kv = g(cur, path)
        if kv is None:
            return "NOKEY", None
        best = None
        for te, e in hist:
            if e["type"] in types and g(e, path) is not None and tk(g(e, path)) == tk(kv) and cond(e):
                best = (te, e)
        return "OK", best

    def mins_since(types, path, cond=lambda e: True):
        st, best = latest(types, path, cond)
        return None if best is None else (t - best[0]) // 60

    def last_field(types, path, field):
        st, best = latest(types, path)
        return None if best is None else g(best[1], field)

    failed = lambda e: e.get("success") is False  # noqa: E731
    ok = lambda e: e.get("success") is True  # noqa: E731

    R["f.agents_90m"] = distinct(90, {"MFS_CASHOUT"}, "account_id", "agent_id", True)
    R["f.bills_20m"] = count(20, {"BILL_PAY"}, "account_id")
    R["f.card_30m"] = count(30, {"CARD_TXN"}, "card_id")
    R["f.card_cnt_5m"] = count(5, {"CARD_TXN"}, "card_id")
    R["f.card_count_10m"] = count(10, {"CARD_TXN"}, "card_id")
    xs = amounts(120, {"CARD_TXN"}, "card_id", True)
    R["f.card_max_120m"] = None if not xs else max(xs)
    xs = amounts(30, {"CARD_TXN"}, "card_id", False)
    R["f.card_max_30m"] = None if not xs else max(xs)
    R["f.card_txn_15m"] = count(15, {"CARD_TXN"}, "card_id")
    R["f.cash_count_60m"] = count(60, {"MFS_CASHOUT"}, "customer.id")
    xs = amounts(45, {"MFS_CASHOUT"}, "account_id", False)
    R["f.cash_max_45m"] = None if not xs else max(xs)
    R["f.cashouts_10m"] = count(10, {"MFS_CASHOUT"}, "account_id")
    R["f.cp_senders_30m"] = distinct(30, {"TRANSFER"}, "counterparty.account_id", "account_id", True)
    xs = amounts(60, {"TRANSFER", "LOGIN"}, "customer.id", False)
    R["f.cust_amt_60m"] = None if xs is None else sum(xs)
    R["f.dev_big_60m"] = count(60, {"TRANSFER", "MFS_CASHOUT"}, "device_id",
                               lambda e: isinstance(e.get("amount"), int) and e["amount"] >= 10000)
    R["f.dev_fail_30m"] = count(30, {"LOGIN"}, "device_id", failed)
    R["f.dev_people_60m"] = distinct(60, {"LOGIN", "TRANSFER"}, "device_id", "customer.id", False)
    R["f.devices_60m"] = distinct(60, {"LOGIN"}, "customer.id", "device_id", False)
    R["f.failed_25m"] = count(25, {"LOGIN"}, "customer.id", failed)
    for n in (20, 30, 45, 60):
        R[f"f.failed_logins_{n}m"] = count(n, {"LOGIN"}, "customer.id", failed)
    R["f.last_memo"] = last_field({"TRANSFER"}, "account_id", "memo")
    R["f.last_out_memo"] = last_field({"TRANSFER", "MFS_CASHOUT"}, "account_id", "memo")
    R["f.last_reset_method"] = last_field({"PASSWORD_RESET"}, "customer.id", "method")
    R["f.mins_since_device_change"] = mins_since({"DEVICE_CHANGE"}, "customer.id")
    R["f.mins_since_fail"] = mins_since({"LOGIN"}, "customer.id", failed)
    R["f.mins_since_login"] = mins_since({"LOGIN"}, "customer.id", ok)
    R["f.mins_since_out"] = mins_since(OUT4, "account_id")
    R["f.mins_since_reset"] = mins_since({"PASSWORD_RESET"}, "customer.id")
    R["f.mins_since_sim_swap"] = mins_since({"SIM_SWAP"}, "customer.id")
    R["f.new_device"] = last_field({"DEVICE_CHANGE"}, "customer.id", "new_device_id")
    R["f.out_cnt_60m"] = count(60, OUT4, "account_id")
    for n in (10, 15, 20, 25, 30):
        R[f"f.out_count_{n}m"] = count(n, OUT4, "account_id")
    xs = amounts(90, {"TRANSFER"}, "account_id", False, lambda e: g(e, "counterparty.first_seen") is None)
    R["f.out_new_sum_90m"] = None if xs is None else sum(xs)
    xs = amounts(30, OUT4, "account_id", True)
    R["f.out_sum_30m_inc"] = None if xs is None else sum(xs)
    for n in (15, 30, 60, 90):
        xs = amounts(n, OUT4, "account_id", False)
        R[f"f.out_sum_{n}m"] = None if xs is None else sum(xs)
    R["f.payers_60m"] = distinct(60, {"TRANSFER"}, "counterparty.account_id", "account_id", False)
    R["f.senders_15m"] = distinct(15, {"TRANSFER"}, "counterparty.account_id", "account_id", True)
    R["f.senders_to_cp_60m"] = distinct(60, {"TRANSFER"}, "counterparty.account_id", "account_id", True)
    R["f.small_card_10m"] = count(10, {"CARD_TXN"}, "card_id",
                                  lambda e: isinstance(e.get("amount"), int) and e["amount"] <= 100)
    xs = amounts(60, {"TRANSFER"}, "account_id", False)
    R["f.tr_max_60m"] = None if not xs else max(xs)

    # built-in facts
    out = cur["type"] in OUT4
    R["account.balance"] = available if out else None
    R["txn.hour"] = ts_hour if out else None
    R["txn.geo_is_home"] = (cur["geo"] == g(cur, "customer.home_geo")) if out and isinstance(cur.get("geo"), str) else None
    R["txn.amount_pct_of_monthly_avg"] = (cur["amount"] * 100 // max(1, g(cur, "customer.avg_monthly_out") or 0)) if out else None
    tr = cur["type"] == "TRANSFER"
    fs = g(cur, "counterparty.first_seen")
    R["counterparty.is_new"] = (fs is None) if tr else None
    if tr and fs is not None:
        import datetime as _d
        R["counterparty.first_seen_days"] = (ts_date - _d.date.fromisoformat(fs)).days
    else:
        R["counterparty.first_seen_days"] = None
    R["counterparty.confirmed_fraud"] = (g(cur, "counterparty.account_id") in fraud_payees) if tr else None
    if tr:
        best = None
        for te, e in hist:
            if (e["type"] == "BENEFICIARY_ADD" and g(e, "customer.id") == g(cur, "customer.id")
                    and g(e, "beneficiary.account_id") == g(cur, "counterparty.account_id")):
                best = te
        R["counterparty.mins_since_beneficiary_add"] = None if best is None else (t - best) // 60
    else:
        R["counterparty.mins_since_beneficiary_add"] = None
    return R
