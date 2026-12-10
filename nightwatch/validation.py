"""Stateless request validation (Problem Statement §7, §8.4).

`validate_event` returns None for a structurally valid event or an `ApiError`.
Session-dependent checks (UNKNOWN_SESSION, UNKNOWN_ACCOUNT) live in the service.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable

from .timeutil import parse_date, parse_ts


@dataclass(frozen=True)
class ApiError(Exception):
    status: int
    code: str

    def body(self) -> dict:
        return {"error": self.code}


MISSING = object()

SEGMENTS = {"STUDENT", "SALARIED", "BUSINESS", "ELDERLY", "EXPAT_FAMILY", "GENERAL"}
AGE_BANDS = {"18-25", "26-35", "36-45", "46-59", "60+"}
RAILS = {"NPSB", "BEFTN", "RTGS", "INTERNAL"}
ENTRY_MODES = {"ONLINE", "POS"}
VERDICTS = {"FRAUD", "LEGIT"}


def _is_int(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


# --- field checkers: return True if the (present, non-null) value is valid ---
def is_str(v: Any) -> bool:
    return isinstance(v, str)


def is_bool(v: Any) -> bool:
    return isinstance(v, bool)


def is_obj(v: Any) -> bool:
    return isinstance(v, dict)


def is_pos_int(v: Any) -> bool:
    return _is_int(v) and v > 0


def is_nonneg_int(v: Any) -> bool:
    return _is_int(v) and v >= 0


def is_ts(v: Any) -> bool:
    return parse_ts(v) is not None


def enum(values: set[str]) -> Callable[[Any], bool]:
    return lambda v: isinstance(v, str) and v in values


Spec = list[tuple[str, Callable[[Any], bool], bool]]  # (path, checker, nullable)

CUSTOMER: Spec = [
    ("customer", is_obj, False),
    ("customer.id", is_str, False),
    ("customer.segment", enum(SEGMENTS), False),
    ("customer.age_band", enum(AGE_BANDS), False),
    ("customer.account_age_days", is_nonneg_int, False),
    ("customer.last_active_days", is_nonneg_int, False),
    ("customer.avg_monthly_out", is_nonneg_int, False),
    ("customer.home_geo", is_str, False),
]
MONEY: Spec = [("account_id", is_str, False), ("amount", is_pos_int, False)]

TYPE_SPECS: dict[str, Spec] = {
    "SESSION_START": [
        ("config", is_obj, False),
        ("config.night_start", is_ts, False),
        ("config.night_end", is_ts, False),
        ("config.hold_capacity_per_hour", is_nonneg_int, False),
        ("config.gap_timeout_ms", is_pos_int, False),
        ("config.accounts", lambda v: isinstance(v, list), False),
        ("config.rules", is_obj, False),
    ],
    "SESSION_END": [],
    "RULES_UPDATE": [("rules", is_obj, False)],
    "ANALYST_VERDICT": [("ref_seq", is_pos_int, False), ("verdict", enum(VERDICTS), False)],
    "BENEFICIARY_ADD": CUSTOMER + [
        ("beneficiary", is_obj, False),
        ("beneficiary.account_id", is_str, False),
        ("beneficiary.bank", is_str, False),
        ("beneficiary.name", is_str, False),
    ],
    "BILL_PAY": CUSTOMER + MONEY + [("biller_category", is_str, False)],
    "CARD_TXN": CUSTOMER + MONEY + [
        ("card_id", is_str, False),
        ("merchant", is_obj, False),
        ("merchant.id", is_str, False),
        ("merchant.category", is_str, False),
        ("merchant.country", is_str, False),
        ("entry_mode", enum(ENTRY_MODES), False),
    ],
    "DEVICE_CHANGE": CUSTOMER + [("old_device_id", is_str, False), ("new_device_id", is_str, False)],
    "LOGIN": CUSTOMER + [("device_id", is_str, False), ("geo", is_str, False), ("success", is_bool, False)],
    "MFS_CASHOUT": CUSTOMER + MONEY + [
        ("agent_id", is_str, False), ("geo", is_str, False), ("memo?", is_str, True),
    ],
    "PASSWORD_RESET": CUSTOMER + [("device_id", is_str, False), ("method", is_str, False)],
    "REMITTANCE_IN": CUSTOMER + MONEY + [("source_country", is_str, False)],
    "SALARY_CREDIT": CUSTOMER + MONEY + [("source", is_str, False)],
    "SIM_SWAP": CUSTOMER,
    "TRANSFER": CUSTOMER + MONEY + [
        ("rail", enum(RAILS), False),
        ("device_id", is_str, False),
        ("geo", is_str, False),
        ("counterparty", is_obj, False),
        ("counterparty.account_id", is_str, False),
        ("counterparty.bank", is_str, False),
        ("counterparty.name", is_str, False),
        # key required, value may be null; when present must be a YYYY-MM-DD date
        ("counterparty.first_seen", lambda v: parse_date(v) is not None, True),
        ("memo?", is_str, True),
    ],
}

EVENT_TYPES = frozenset(TYPE_SPECS)


def get_path(obj: Any, path: str) -> Any:
    cur = obj
    for part in path.split("."):
        if not isinstance(cur, dict) or part not in cur:
            return MISSING
        cur = cur[part]
    return cur


def _check(event: dict, spec: Spec) -> ApiError | None:
    for raw_path, checker, nullable in spec:
        optional = raw_path.endswith("?")
        path = raw_path.rstrip("?")
        value = get_path(event, path)
        if value is MISSING:
            if optional:
                continue
            return ApiError(400, "MISSING_FIELD")
        if value is None:
            if nullable:
                continue
            return ApiError(400, "MISSING_FIELD")
        if not checker(value):
            return ApiError(400, "INVALID_FIELD")
    return None


def _check_accounts(accounts: list) -> ApiError | None:
    seen: set[str] = set()
    for acc in accounts:
        if not isinstance(acc, dict):
            return ApiError(400, "INVALID_FIELD")
        for key, checker in (("account_id", is_str), ("customer_id", is_str), ("balance", is_nonneg_int)):
            v = acc.get(key, MISSING)
            if v is MISSING or v is None:
                return ApiError(400, "MISSING_FIELD")
            if not checker(v):
                return ApiError(400, "INVALID_FIELD")
        if acc["account_id"] in seen:
            return ApiError(400, "INVALID_FIELD")
        seen.add(acc["account_id"])
    return None


def validate_event(event: Any) -> ApiError | None:
    if not isinstance(event, dict):
        return ApiError(400, "MALFORMED_JSON")
    # Envelope
    for key in ("session_id", "seq", "type", "ts", "received_at"):
        v = event.get(key, MISSING)
        if v is MISSING or v is None:
            return ApiError(400, "MISSING_FIELD")
    if not isinstance(event["session_id"], str) or not event["session_id"]:
        return ApiError(400, "INVALID_FIELD")
    if not is_pos_int(event["seq"]):
        return ApiError(400, "INVALID_FIELD")
    if not isinstance(event["type"], str):
        return ApiError(400, "INVALID_FIELD")
    ts, received = parse_ts(event["ts"]), parse_ts(event["received_at"])
    if ts is None or received is None:
        return ApiError(400, "INVALID_FIELD")
    if received < ts:  # "never earlier than ts"
        return ApiError(400, "INVALID_FIELD")
    spec = TYPE_SPECS.get(event["type"])
    if spec is None:
        return ApiError(400, "UNKNOWN_TYPE")
    err = _check(event, spec)
    if err:
        return err
    if event["type"] == "SESSION_START":
        return _check_accounts(event["config"]["accounts"])
    return None
