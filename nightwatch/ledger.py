"""Per-night bank ledger (Problem Statement §10.1, §10.3–10.5).

Only *available* balance is observable through the API, so the ledger tracks
available balance directly plus every open hold (reservation).
"""
from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(slots=True)
class Account:
    account_id: str
    customer_id: str
    available: int
    frozen: bool = False


@dataclass(slots=True)
class Hold:
    seq: int
    account_id: str
    amount: int
    credit_to: str | None  # receiving A- account of an INTERNAL transfer
    open: bool = True


@dataclass(slots=True)
class Ledger:
    accounts: dict[str, Account] = field(default_factory=dict)
    holds: dict[int, Hold] = field(default_factory=dict)
    hold_capacity_per_hour: int = 0
    holds_used: dict[str, int] = field(default_factory=dict)  # Dhaka hour bucket -> final HOLDs

    @classmethod
    def from_config(cls, config: dict) -> "Ledger":
        led = cls(hold_capacity_per_hour=int(config.get("hold_capacity_per_hour", 0)))
        for a in config.get("accounts", []):
            led.accounts[a["account_id"]] = Account(a["account_id"], a["customer_id"], int(a["balance"]))
        return led

    def has(self, account_id: object) -> bool:
        return isinstance(account_id, str) and account_id in self.accounts

    def available(self, account_id: str) -> int:
        return self.accounts[account_id].available

    # -- money movements ----------------------------------------------------
    def credit(self, account_id: str, amount: int) -> None:
        self.accounts[account_id].available += amount  # credits land even on frozen accounts

    def debit(self, account_id: str, amount: int, credit_to: str | None) -> None:
        self.accounts[account_id].available -= amount
        if credit_to is not None and credit_to in self.accounts:
            self.credit(credit_to, amount)

    def reserve(self, seq: int, account_id: str, amount: int, credit_to: str | None) -> None:
        self.accounts[account_id].available -= amount
        self.holds[seq] = Hold(seq, account_id, amount, credit_to)

    def resolve_hold(self, seq: int, verdict: str) -> bool:
        """Apply an analyst verdict to an open hold. Returns True if money moved."""
        h = self.holds.get(seq)
        if h is None or not h.open:
            return False
        h.open = False
        if verdict == "FRAUD":  # released: reservation returns to the sender
            self.accounts[h.account_id].available += h.amount
        elif verdict == "LEGIT":  # captured: reservation becomes a final debit
            if h.credit_to is not None and h.credit_to in self.accounts:
                self.credit(h.credit_to, h.amount)
        return True

    # -- analyst capacity -----------------------------------------------------
    def capacity_left(self, bucket: str) -> bool:
        return self.holds_used.get(bucket, 0) < self.hold_capacity_per_hour

    def use_capacity(self, bucket: str) -> None:
        self.holds_used[bucket] = self.holds_used.get(bucket, 0) + 1

    def freeze(self, account_id: str) -> None:
        self.accounts[account_id].frozen = True
