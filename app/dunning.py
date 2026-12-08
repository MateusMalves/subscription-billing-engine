"""Pure dunning (payment retry) schedule.

Retry delays in days after the 1st, 2nd, 3rd... failure. After the
schedule is exhausted no further automatic retry is offered; the
billing cycle cancels the subscription once the grace period ends.
"""

from __future__ import annotations

from datetime import datetime, timedelta

RETRY_DELAYS_DAYS: tuple[int, ...] = (1, 3, 5, 7, 10)


def next_retry_at(failed_attempts: int, failed_at: datetime) -> datetime | None:
    """When to retry after `failed_attempts` consecutive failures.

    Returns None when the retry schedule is exhausted.
    """
    if failed_attempts < 1:
        raise ValueError("failed_attempts must be >= 1")
    index = failed_attempts - 1
    if index >= len(RETRY_DELAYS_DAYS):
        return None
    return failed_at + timedelta(days=RETRY_DELAYS_DAYS[index])


def retries_remaining(failed_attempts: int) -> int:
    return max(0, len(RETRY_DELAYS_DAYS) - max(failed_attempts - 1, 0))


def past_grace(first_failed_at: datetime, now: datetime, grace_days: int) -> bool:
    return now >= first_failed_at + timedelta(days=grace_days)
