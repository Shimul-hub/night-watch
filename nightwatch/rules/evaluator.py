"""Exact evaluation of compiled conditions (Rule Language §1.3–1.4).

Every condition is exactly true or false; nothing raises.  Types are strict:
booleans are not numbers, and a leaf on a missing/null or wrongly-typed fact is
false for every operator except `is_missing` (including neq / not_in).
"""
from __future__ import annotations

import unicodedata
from typing import Any, Callable, Iterator

Resolver = Callable[[str], Any]


def _is_num(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _same_type(a: Any, b: Any) -> bool:
    if isinstance(a, bool) or isinstance(b, bool):
        return isinstance(a, bool) and isinstance(b, bool)
    if _is_num(a) and _is_num(b):
        return True
    if isinstance(a, str) and isinstance(b, str):
        return True
    return False


def _eq(a: Any, b: Any) -> bool:
    return _same_type(a, b) and a == b


def _norm(s: str) -> str:
    return unicodedata.normalize("NFC", s).lower()


def eval_leaf(fact_value: Any, op: Any, value: Any) -> bool:
    if op == "is_missing":
        return fact_value is None
    if fact_value is None or isinstance(fact_value, (list, dict)):
        return False
    if op == "eq":
        return _eq(fact_value, value)
    if op == "neq":
        return _same_type(fact_value, value) and fact_value != value
    if op in ("gt", "gte", "lt", "lte"):
        if not (_is_num(fact_value) and _is_num(value)):
            return False
        return {"gt": fact_value > value, "gte": fact_value >= value,
                "lt": fact_value < value, "lte": fact_value <= value}[op]
    if op in ("in", "not_in"):
        if not isinstance(value, list):
            return False
        hit = any(_eq(fact_value, el) for el in value)
        return hit if op == "in" else not hit
    if op == "contains_any":
        if not isinstance(fact_value, str) or not isinstance(value, list):
            return False
        hay = _norm(fact_value)
        return any(isinstance(el, str) and _norm(el) in hay for el in value)
    return False


def evaluate(cond: Any, resolve: Resolver) -> bool:
    if not isinstance(cond, dict):
        return False
    if "all" in cond:
        children = cond["all"]
        return isinstance(children, list) and all(evaluate(c, resolve) for c in children)
    if "any" in cond:
        children = cond["any"]
        return isinstance(children, list) and any(evaluate(c, resolve) for c in children)
    if "not" in cond:
        return not evaluate(cond["not"], resolve)
    if "fact" in cond:
        return eval_leaf(resolve(cond["fact"]), cond.get("op"), cond.get("value"))
    return False


def facts_read(cond: Any) -> Iterator[str]:
    """Every fact keyword a condition reads, in first-appearance order."""
    if not isinstance(cond, dict):
        return
    if "all" in cond or "any" in cond:
        for c in cond.get("all", cond.get("any")) or []:
            yield from facts_read(c)
    elif "not" in cond:
        yield from facts_read(cond["not"])
    elif isinstance(cond.get("fact"), str):
        yield cond["fact"]
