"""Did a scheduled stop time pass while a run was up?

The Python strategy host and the OpenScript runner stop a run with a cron job. A server that was
down over the stop, or a job that woke too late, leaves no trace: the run goes on, or is started
again after the restart, until the next day's stop.
"""

from datetime import datetime, timedelta

import pytz

IST = pytz.timezone("Asia/Kolkata")
_DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")


def missed_stop(
    started_at: datetime | str | None,
    now: datetime,
    days: list[str] | None,
    stop_time: str | None,
    margin: timedelta = timedelta(0),
) -> bool:
    """True if a scheduled day's ``stop_time`` (IST) passed after ``started_at``.

    A run started after that day's stop (by hand) has not missed it. ``margin`` leaves the cron
    job the time to make the stop itself. No stop time, or a start time that cannot be read,
    is False: there is nothing to say the run is late.
    """
    if not stop_time or not started_at:
        return False
    try:
        if isinstance(started_at, str):
            # The OpenScript record writes "2026-01-05 09:15:00 IST", the strategy host ISO.
            started_at = datetime.fromisoformat(started_at.removesuffix(" IST"))
        if started_at.tzinfo is None:
            started_at = IST.localize(started_at)
        hour, minute = (int(part) for part in stop_time.split(":"))
        wanted = {day.lower() for day in days or _DAYS[:5]}
        day = started_at.astimezone(IST).date()
        latest = now - margin
        # Eight days hold every weekday once, so an older start needs no longer a walk.
        day = max(day, latest.astimezone(IST).date() - timedelta(days=8))
        while day <= latest.astimezone(IST).date():
            stop = IST.localize(datetime(day.year, day.month, day.day, hour, minute))
            if _DAYS[day.weekday()] in wanted and started_at < stop <= latest:
                return True
            day += timedelta(days=1)
    except (ValueError, TypeError, AttributeError):
        return False
    return False
