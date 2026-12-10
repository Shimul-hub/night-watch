"""Compiled ruleset model and ruleset evaluation (Problem Statement §10.2 step 4)."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Any, Callable

from ..keywords import DECISIONS, GRADED_FACTS, REASONS
from .evaluator import evaluate, facts_read

SEVERITY = {"APPROVE": 0, "HOLD": 1, "DECLINE": 2}

# How several matching (non-stop) rules combine into one decision.
#   severity: the most severe matched decision wins (DECLINE > HOLD > APPROVE)
#   first:    the first matched rule (in evaluation order) decides
DECISION_POLICY = os.getenv("NW_DECISION_POLICY", "severity")


@dataclass(frozen=True, slots=True)
class CompiledRule:
    id: str
    priority: int
    enabled: bool
    when: dict
    decision: str
    reason: str
    freeze: bool
    stop: bool
    text: str = ""

    @property
    def order_key(self) -> tuple:
        # Lower priority first; ties by id in ascending code-point order.
        return (self.priority, self.id)


@dataclass(slots=True)
class Ruleset:
    version: str
    default_decision: str
    default_reason: str
    rules: list[CompiledRule] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.rules = sorted(self.rules, key=lambda r: r.order_key)

    @property
    def enabled_rules(self) -> list[CompiledRule]:
        return [r for r in self.rules if r.enabled]

    def graded_facts(self) -> list[str]:
        """Features + built-in facts read by any enabled rule (echoed in `facts`)."""
        seen: dict[str, None] = {}
        for r in self.enabled_rules:
            for f in facts_read(r.when):
                if f in GRADED_FACTS:
                    seen.setdefault(f, None)
        return list(seen)

    @staticmethod
    def default_only(raw: dict) -> "Ruleset":
        raw = raw if isinstance(raw, dict) else {}
        d = raw.get("default")
        d = d if isinstance(d, dict) else {}
        return Ruleset(str(raw.get("version", "")), _dec(d.get("decision")), _rsn(d.get("reason")), [])


def _dec(v: Any) -> str:
    return v if v in DECISIONS else "APPROVE"


def _rsn(v: Any) -> str:
    return v if v in REASONS else "NONE"


@dataclass(slots=True)
class RuleOutcome:
    decision: str
    reason_codes: list[str]
    matched_rules: list[str]
    freeze: bool
    deciding_rule: str | None


def run_ruleset(rs: Ruleset, resolve: Callable[[str], Any]) -> RuleOutcome:
    matched: list[CompiledRule] = []
    for rule in rs.enabled_rules:
        if evaluate(rule.when, resolve):
            matched.append(rule)
            if rule.stop:
                break
    if not matched:
        return RuleOutcome(rs.default_decision, [rs.default_reason], [], False, None)

    if DECISION_POLICY == "first":
        decider = matched[0]
    else:
        decider = max(matched, key=lambda r: SEVERITY[r.decision])  # first of the most severe
    decision = decider.decision

    reasons: list[str] = []
    for r in matched:
        if r.reason not in reasons:
            reasons.append(r.reason)
    if len(reasons) > 1 and "NONE" in reasons:
        reasons = [r for r in reasons if r != "NONE"]

    freeze = decision == "DECLINE" and any(r.decision == "DECLINE" and r.freeze for r in matched)
    return RuleOutcome(decision, reasons, [r.id for r in matched], freeze, decider.id)
