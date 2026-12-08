from datetime import UTC, datetime, timedelta

import pytest

from app.dunning import RETRY_DELAYS_DAYS, next_retry_at, past_grace, retries_remaining

UTC = UTC
FAILED_AT = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)


def test_retry_schedule_follows_delays():
    for attempt, delay in enumerate(RETRY_DELAYS_DAYS, start=1):
        assert next_retry_at(attempt, FAILED_AT) == FAILED_AT + timedelta(days=delay)


def test_retry_schedule_exhausted_returns_none():
    assert next_retry_at(len(RETRY_DELAYS_DAYS) + 1, FAILED_AT) is None
    assert retries_remaining(len(RETRY_DELAYS_DAYS) + 1) == 0


def test_retry_requires_at_least_one_failure():
    with pytest.raises(ValueError):
        next_retry_at(0, FAILED_AT)


def test_past_grace_boundary():
    assert past_grace(FAILED_AT, FAILED_AT + timedelta(days=13), grace_days=14) is False
    assert past_grace(FAILED_AT, FAILED_AT + timedelta(days=14), grace_days=14) is True
