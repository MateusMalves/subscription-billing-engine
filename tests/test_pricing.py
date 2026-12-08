from datetime import UTC, datetime

import pytest

from app.pricing import add_months, compute_tax, prorate

UTC = UTC


def test_add_months_clamps_month_end():
    assert add_months(datetime(2026, 1, 31, tzinfo=UTC), 1) == datetime(
        2026, 2, 28, tzinfo=UTC
    )
    assert add_months(datetime(2026, 1, 31, tzinfo=UTC), 12) == datetime(
        2027, 1, 31, tzinfo=UTC
    )


def test_compute_tax_rounds_half_up():
    assert compute_tax(999, 1000) == 100  # 99.9 -> 100
    assert compute_tax(5, 1000) == 1  # 0.5 -> 1 (half up, not banker's)
    assert compute_tax(1000, 0) == 0
    assert compute_tax(0, 1000) == 0


def test_prorate_mid_period_upgrade():
    start = datetime(2026, 1, 1, tzinfo=UTC)
    end = datetime(2026, 1, 31, tzinfo=UTC)  # 30 days
    change = datetime(2026, 1, 16, tzinfo=UTC)  # half remaining
    result = prorate(3000, 9000, start, end, change)
    assert result.credit_cents == 1500
    assert result.charge_cents == 4500
    assert result.net_cents == 3000
    assert result.is_downgrade is False


def test_prorate_downgrade_is_negative():
    start = datetime(2026, 1, 1, tzinfo=UTC)
    end = datetime(2026, 1, 31, tzinfo=UTC)
    change = datetime(2026, 1, 16, tzinfo=UTC)
    result = prorate(9000, 3000, start, end, change)
    assert result.net_cents == -3000
    assert result.is_downgrade is True


def test_prorate_rejects_change_outside_period():
    start = datetime(2026, 1, 1, tzinfo=UTC)
    end = datetime(2026, 1, 31, tzinfo=UTC)
    with pytest.raises(ValueError):
        prorate(100, 200, start, end, datetime(2026, 2, 1, tzinfo=UTC))
    with pytest.raises(ValueError):
        prorate(100, 200, start, end, end)  # end is exclusive
