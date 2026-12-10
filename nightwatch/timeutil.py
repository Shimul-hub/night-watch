"""Strict timestamp handling.  All clock maths is done in Bangladesh time (UTC+06:00)."""
from __future__ import annotations

import re
from datetime import date, datetime, timedelta, timezone

DHAKA = timezone(timedelta(hours=6))
_TS_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:Z|[+-]\d{2}:\d{2})$")
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def parse_ts(value: object) -> datetime | None:
    """Parse an ISO-8601 timestamp with explicit offset; None if malformed."""
    if not isinstance(value, str) or not _TS_RE.match(value):
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        return None
    return dt.astimezone(DHAKA)


def parse_date(value: object) -> date | None:
    if not isinstance(value, str) or not _DATE_RE.match(value):
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        return None


def epoch(dt: datetime) -> int:
    return int(dt.timestamp())


def whole_minutes(seconds: float) -> int:
    """Whole minutes, rounded down (never negative for well-ordered nights)."""
    return int(seconds // 60)


def hour_bucket(dt: datetime) -> str:
    """The Dhaka clock hour an event happened in (used for analyst capacity)."""
    d = dt.astimezone(DHAKA)
    return d.strftime("%Y-%m-%dT%H")
