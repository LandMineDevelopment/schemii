"""Strict ISO calendar operations for generated SQLite queries."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
import re
from typing import Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


_KINDS = {
    "date": "date",
    "iso_date": "date",
    "datetime": "naive",
    "timestamp": "naive",
    "timestamp without time zone": "naive",
    "iso_datetime": "naive",
    "timestamp with time zone": "utc",
    "timestamptz": "utc",
    "iso_datetime_utc": "utc",
}
_DATETIME = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}[T ][0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,6})?"
)


def encoding(declaration: str) -> str | None:
    return _KINDS.get(" ".join(declaration.lower().split()))


def temporal_family(declaration: str) -> Literal["date", "timestamp"] | None:
    kind = encoding(declaration)
    if not kind:
        return None
    return "date" if kind == "date" else "timestamp"


def validate_period(unit: str, week_start: str) -> None:
    if (
        type(unit) is not str
        or unit not in ("day", "week", "month", "year")
        or type(week_start) is not str
        or week_start not in ("monday", "sunday")
    ):
        raise ValueError("Unsupported time bucket")


def validate_zone(zone: str) -> None:
    # Reject host-dependent aliases and alternate zone databases.
    if (
        type(zone) is not str
        or not 1 <= len(zone) <= 100
        or zone.startswith(("posix/", "right/"))
        or zone in ("localtime", "posixrules")
    ):
        raise ValueError("Unsupported time zone")
    try:
        ZoneInfo(zone)
    except (ValueError, ZoneInfoNotFoundError, OSError):
        raise ValueError("Unsupported time zone") from None


def iso_date(value: object) -> date:
    if type(value) is str and len(value) == 10:
        parsed = date.fromisoformat(value)
        if parsed.isoformat() == value:
            return parsed
    raise ValueError("Expected a calendar date in YYYY-MM-DD format")


def _calendar_day(value: str, kind: str, zone: str) -> date:
    if kind == "date":
        return iso_date(value)
    if type(value) is not str or len(value) > 32:
        raise ValueError("Expected an ISO timestamp")
    if kind == "utc":
        # An instant requires explicit UTC. Never guess an offset at a DST
        # boundary or silently truncate beyond Python's microsecond resolution.
        if not value.endswith(("Z", "+00:00")):
            raise ValueError("Expected a UTC timestamp")
        value = value[:-1] if value.endswith("Z") else value[:-6]
    if not _DATETIME.fullmatch(value):
        raise ValueError("Expected an ISO timestamp")
    moment = datetime.fromisoformat(value)
    if kind == "utc":
        moment = moment.replace(tzinfo=timezone.utc).astimezone(ZoneInfo(zone))
    return moment.date()


def _start(day: date, unit: str, week_start: str) -> date:
    if unit == "week":
        first = 0 if week_start == "monday" else 6
        return day - timedelta(days=(day.weekday() - first) % 7)
    if unit == "month":
        return day.replace(day=1)
    if unit == "year":
        return day.replace(month=1, day=1)
    return day


def bucket(
    value: str | None, kind: str, unit: str, zone: str, week_start: str
) -> str | None:
    if value is None:
        return None
    return _start(_calendar_day(value, kind, zone), unit, week_start).isoformat()


def previous(
    value: str | None, unit: str, prior_year: int, week_start: str
) -> str | None:
    if value is None:
        return None
    day = iso_date(value)
    if prior_year or unit == "year":
        if day.month == 2 and day.day == 29:
            day = day.replace(day=28)
        day = day.replace(year=day.year - 1)
        if unit == "week":
            day = _start(day, unit, week_start)
    elif unit == "month":
        day = (day.replace(day=1) - timedelta(days=1)).replace(day=1)
    else:
        day -= timedelta(days=7 if unit == "week" else 1)
    return day.isoformat()
