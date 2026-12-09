"""Date filters on timestamp columns that can use the column's index.

`created_at__date__gte=...` (or TruncDate) converts every row's timestamp
to a date before comparing, so the database can't use the index and
scans the whole table. Comparing the timestamp itself against the start
of a local day gives the same rows and can use the index.

Ranges are half-open: from the start of `date_from` up to, but not
including, the start of the day after `date_to`, both in the current
time zone (Asia/Karachi, which has no daylight saving).
"""
from datetime import datetime, timedelta

from django.utils import timezone


def local_day_start(day):
    """The first moment of `day` in the current time zone (aware)."""
    return timezone.make_aware(
        datetime.combine(day, datetime.min.time()),
        timezone.get_current_timezone(),
    )


def local_day_end_exclusive(day):
    """The first moment of the day after `day` (use with `__lt`)."""
    return local_day_start(day + timedelta(days=1))
