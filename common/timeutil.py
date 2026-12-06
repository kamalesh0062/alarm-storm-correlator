"""ISO-8601 UTC helpers. Every timestamp stored or exchanged uses :func:`to_iso`,
so plain string comparison in SQLite orders correctly."""

from __future__ import annotations

from datetime import datetime, timezone


def to_iso(dt: datetime) -> str:
    """Canonical form: ``2026-01-15T08:00:00.000Z`` (UTC, millisecond precision)."""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    dt = dt.astimezone(timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%S.") + f"{dt.microsecond // 1000:03d}Z"


def parse_iso(value: str | datetime) -> datetime:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    dt = datetime.fromisoformat(text)
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def normalize(value: str | datetime) -> str:
    return to_iso(parse_iso(value))


def epoch(value: str | datetime) -> float:
    return parse_iso(value).timestamp()


def utcnow_iso() -> str:
    return to_iso(datetime.now(timezone.utc))
