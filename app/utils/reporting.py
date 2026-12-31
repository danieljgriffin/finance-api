"""UK reporting boundaries. Database timestamps are naive UTC."""
from datetime import date, datetime, time, timezone
from typing import Optional
from zoneinfo import ZoneInfo


LONDON = ZoneInfo("Europe/London")


def uk_time(timestamp: datetime) -> datetime:
    if timestamp.tzinfo is None:
        timestamp = timestamp.replace(tzinfo=timezone.utc)
    return timestamp.astimezone(LONDON)


def reporting_day() -> date:
    return datetime.now(LONDON).date()


def is_close_window(day: date, observed: Optional[datetime]) -> bool:
    """A daily close must be observed in the final half-hour of that UK date."""
    if observed is None:
        return False
    local = uk_time(observed)
    return local.date() == day and local.time() >= time(23, 30)


def utc_start(day: date) -> datetime:
    return datetime.combine(day, time.min, tzinfo=LONDON).astimezone(timezone.utc).replace(tzinfo=None)
