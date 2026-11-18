"""Closed Moscow calendar days eligible for management reporting."""

from datetime import date, datetime, timezone

from .seller import _moscow_midnight


def moscow_date(instant=None):
    instant = datetime.now(timezone.utc) if instant is None else instant
    if instant.tzinfo is None or instant.utcoffset() is None:
        raise ValueError("Reporting timestamps must include a timezone")
    return instant.astimezone(_moscow_midnight(instant.date()).tzinfo).date()


def completed_days(days, *, now=None, captured_at=None):
    cutoff = moscow_date(now)
    if captured_at is not None:
        captured = datetime.fromisoformat(captured_at)
        cutoff = min(cutoff, moscow_date(captured))
    return {day: value for day, value in days.items() if date.fromisoformat(day) < cutoff}
