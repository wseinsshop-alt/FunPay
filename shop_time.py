"""Moscow calendar boundaries for reports and schedules. Storage uses Unix time."""

from datetime import timedelta, timezone

OFFSET = 3 * 3600
MSK = timezone(timedelta(seconds=OFFSET), "MSK")


def midnight(timestamp, days=1):
    return ((int(timestamp) + OFFSET) // 86400 - days + 1) * 86400 - OFFSET
