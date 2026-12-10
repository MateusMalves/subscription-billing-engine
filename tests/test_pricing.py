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


def _advance_repeatedly(start, anchor_day, steps):
    current = start
    dates = [current]
    for _ in range(steps):
        current = add_months(current, 1, anchor_day=anchor_day)
        dates.append(current)
    return dates


def test_add_months_anchor_day_31_never_drifts():
    dates = _advance_repeatedly(datetime(2026, 1, 31, tzinfo=UTC), 31, 12)
    assert [d.strftime("%Y-%m-%d") for d in dates] == [
        "2026-01-31",
        "2026-02-28",  # clamped, February 2026 has 28 days
        "2026-03-31",  # back to the anchor, no drift to 28
        "2026-04-30",
        "2026-05-31",
        "2026-06-30",
        "2026-07-31",
        "2026-08-31",
        "2026-09-30",
        "2026-10-31",
        "2026-11-30",
        "2026-12-31",
        "2027-01-31",
    ]


def test_add_months_anchor_day_31_leap_year_february():
    dates = _advance_repeatedly(datetime(2028, 1, 31, tzinfo=UTC), 31, 3)
    assert [d.strftime("%Y-%m-%d") for d in dates] == [
        "2028-01-31",
        "2028-02-29",  # leap year
        "2028-03-31",
        "2028-04-30",
    ]


@pytest.mark.parametrize(
    ("start", "expected"),
    [
        # Anchor 29: clamps only in non-leap February, then returns.
        (
            datetime(2028, 2, 29, tzinfo=UTC),
            ["2028-02-29", "2028-03-29", "2028-04-29"],
        ),
        (
            datetime(2027, 1, 29, tzinfo=UTC),
            ["2027-01-29", "2027-02-28", "2027-03-29"],
        ),
        # Anchor 30: clamps in February, returns in March.
        (
            datetime(2026, 1, 30, tzinfo=UTC),
            ["2026-01-30", "2026-02-28", "2026-03-30"],
        ),
        # Started on the last day of February: anchor is the literal
        # day 28, not "month end", so March stays on the 28th.
        (
            datetime(2026, 2, 28, tzinfo=UTC),
            ["2026-02-28", "2026-03-28", "2026-04-28"],
        ),
    ],
)
def test_add_months_anchor_start_days_28_to_30(start, expected):
    dates = _advance_repeatedly(start, start.day, len(expected) - 1)
    assert [d.strftime("%Y-%m-%d") for d in dates] == expected


def test_add_months_anchor_multi_month_intervals():
    jan31 = datetime(2026, 1, 31, tzinfo=UTC)
    # Quarterly from the anchor, not from a clamped intermediate.
    assert add_months(jan31, 3, anchor_day=31) == datetime(2026, 4, 30, tzinfo=UTC)
    feb28 = add_months(jan31, 1, anchor_day=31)
    assert add_months(feb28, 3, anchor_day=31) == datetime(2026, 5, 31, tzinfo=UTC)
    # Annual interval landing in a leap February.
    assert add_months(
        datetime(2027, 2, 28, tzinfo=UTC), 12, anchor_day=29
    ) == datetime(2028, 2, 29, tzinfo=UTC)
    # Negative months keep the anchor too.
    assert add_months(
        datetime(2026, 3, 31, tzinfo=UTC), -1, anchor_day=31
    ) == datetime(2026, 2, 28, tzinfo=UTC)


def test_add_months_rejects_invalid_anchor_day():
    with pytest.raises(ValueError):
        add_months(datetime(2026, 1, 31, tzinfo=UTC), 1, anchor_day=0)
    with pytest.raises(ValueError):
        add_months(datetime(2026, 1, 31, tzinfo=UTC), 1, anchor_day=32)
