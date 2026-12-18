"""UTC storage, display-timezone (IST by default) presentation."""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

from app import config


def to_local(dt_utc: datetime | None) -> datetime | None:
    if dt_utc is None:
        return None
    return dt_utc.replace(tzinfo=timezone.utc).astimezone(config.settings.display_tz)


def fmt(dt_utc: datetime | None, pattern: str = "%a %d %b, %I:%M %p") -> str:
    loc = to_local(dt_utc)
    return loc.strftime(pattern) if loc else ""


def local_input_to_utc(value: str) -> datetime:
    """'2026-12-20T18:30' typed in the display timezone -> naive UTC."""
    naive = datetime.fromisoformat(value.strip())
    if naive.tzinfo is None:
        naive = naive.replace(tzinfo=config.settings.display_tz)
    return naive.astimezone(timezone.utc).replace(tzinfo=None)


def local_today() -> date:
    return datetime.now(config.settings.display_tz).date()


def local_day_bounds_utc(d: date) -> tuple[datetime, datetime]:
    start = datetime(d.year, d.month, d.day, tzinfo=config.settings.display_tz)
    return (start.astimezone(timezone.utc).replace(tzinfo=None),
            (start + timedelta(days=1)).astimezone(timezone.utc).replace(tzinfo=None))


def week_bounds_utc(dt_utc: datetime) -> tuple[datetime, datetime]:
    """Monday 00:00 to next Monday 00:00 in the display timezone, as UTC."""
    loc = to_local(dt_utc).date()
    monday = loc - timedelta(days=loc.weekday())
    return local_day_bounds_utc(monday)[0], local_day_bounds_utc(monday + timedelta(days=7))[0]
