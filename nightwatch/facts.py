"""Fact resolution: event fields, built-in facts and history features.

`FactContext` resolves any keyword lazily and memoises it, so a fact read by
several rules (or echoed in `facts`) is computed exactly once per event.
Missing values are represented by `None` (Rule Language §1.4: missing == null).
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable

from .keywords import BUILTIN_FACTS, EVENT_FIELDS, FEATURE_SPECS, MONEY_OUT_TYPES
from .timeutil import parse_date, whole_minutes
from .validation import MISSING, get_path


@dataclass(slots=True)
class HistEvent:
    seq: int
    type: str
    t: int  # epoch seconds of ts
    event: dict


def _value(ev: dict, path: str) -> Any:
    """Dotted lookup; MISSING and null both collapse to None."""
    v = get_path(ev, path)
    return None if v is MISSING else v


def _typed_key(v: Any) -> tuple:
    """Distinct-count identity: values of different JSON types differ."""
    if isinstance(v, bool):
        return ("bool", v)
    if isinstance(v, (int, float)):
        return ("num", v)
    if isinstance(v, str):
        return ("str", v)
    return ("other", repr(v))


def _passes(ev: dict, filt: tuple | None) -> bool:
    if filt is None:
        return True
    path, op, target = filt
    v = _value(ev, path)
    if op == "is_missing":
        return v is None
    if v is None:
        return False
    if op == "eq":
        return type(v) is type(target) and v == target
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return False
    if op == "gte":
        return v >= target
    if op == "lte":
        return v <= target
    raise ValueError(op)


def compute_feature(name: str, current: dict, t_now: int, history: Iterable[HistEvent]) -> Any:
    spec = FEATURE_SPECS[name]
    key_path = spec["key"]
    key_val = _value(current, key_path)
    if key_val is None:  # the current event has no value at the feature's key
        return None
    types, filt, field, window, kind = spec["types"], spec["filt"], spec["field"], spec["window"], spec["kind"]
    key_id = _typed_key(key_val)

    def qualifies(ev: dict, ev_type: str) -> bool:
        if ev_type not in types:
            return False
        kv = _value(ev, key_path)
        if kv is None or _typed_key(kv) != key_id:
            return False
        return _passes(ev, filt)

    if kind in ("last", "mins_since"):
        latest: HistEvent | None = None
        for h in history:  # history is in seq order => last match is latest
            if qualifies(h.event, h.type):
                latest = h
        if latest is None:
            return None
        if kind == "mins_since":
            return whole_minutes(t_now - latest.t)
        v = _value(latest.event, field)
        return v

    lo = t_now - window * 60
    pool: list[dict] = [h.event for h in history if lo <= h.t <= t_now and qualifies(h.event, h.type)]
    if spec["inc"] and qualifies(current, current.get("type")):
        pool.append(current)

    if kind == "count":
        return len(pool)
    if kind == "distinct":
        return len({_typed_key(v) for v in (_value(e, field) for e in pool) if v is not None})
    nums = [v for v in (_value(e, field) for e in pool) if isinstance(v, (int, float)) and not isinstance(v, bool)]
    if kind == "sum":
        return sum(nums)
    if kind == "max":
        return max(nums) if nums else None
    raise ValueError(kind)


class FactContext:
    """Resolves facts for one event that reached the rule engine."""

    def __init__(self, event: dict, t_now: int, ts_date, history: list[HistEvent],
                 available_balance: int | None, confirmed_fraud_payees: set[str]):
        self.event = event
        self.t_now = t_now
        self.ts_date = ts_date
        self.history = history
        self.available_balance = available_balance
        self.fraud_payees = confirmed_fraud_payees
        self._cache: dict[str, Any] = {}

    def get(self, name: str) -> Any:
        if name in self._cache:
            return self._cache[name]
        v = self._resolve(name)
        self._cache[name] = v
        return v

    # ------------------------------------------------------------------
    def _resolve(self, name: str) -> Any:
        if not isinstance(name, str):
            return None
        if name in EVENT_FIELDS:
            v = _value(self.event, name[len("event."):])
            return None if isinstance(v, (list, dict)) else v
        if name in FEATURE_SPECS:
            return compute_feature(name, self.event, self.t_now, self.history)
        if name in BUILTIN_FACTS:
            return self._builtin(name)
        return None  # anything the keyword table does not define is missing

    def _builtin(self, name: str) -> Any:
        ev = self.event
        etype = ev.get("type")
        money_out = etype in MONEY_OUT_TYPES
        if name == "account.balance":
            return self.available_balance if money_out else None
        if name == "txn.hour":
            return int(self.ts_date.hour) if money_out else None
        if name == "txn.geo_is_home":
            geo, home = _value(ev, "geo"), _value(ev, "customer.home_geo")
            if not money_out or not isinstance(geo, str) or not isinstance(home, str):
                return None
            return geo == home
        if name == "txn.amount_pct_of_monthly_avg":
            amount, avg = _value(ev, "amount"), _value(ev, "customer.avg_monthly_out")
            if not money_out or not isinstance(amount, int) or isinstance(amount, bool):
                return None
            avg = avg if isinstance(avg, int) and not isinstance(avg, bool) else 0
            return (amount * 100) // max(1, avg)
        if etype != "TRANSFER":
            return None
        cp = ev.get("counterparty") or {}
        if name == "counterparty.is_new":
            return cp.get("first_seen") is None
        if name == "counterparty.first_seen_days":
            d = parse_date(cp.get("first_seen"))
            return None if d is None else (self.ts_date.date() - d).days
        if name == "counterparty.confirmed_fraud":
            return cp.get("account_id") in self.fraud_payees
        if name == "counterparty.mins_since_beneficiary_add":
            payee = cp.get("account_id")
            cust = _value(ev, "customer.id")
            latest = None
            for h in self.history:
                if (h.type == "BENEFICIARY_ADD" and _value(h.event, "customer.id") == cust
                        and _value(h.event, "beneficiary.account_id") == payee):
                    latest = h
            return None if latest is None else whole_minutes(self.t_now - latest.t)
        return None
