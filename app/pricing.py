"""Pure pricing helpers: calendar math, proration and tax.

Money is always integer cents. Rates are basis points (1 bps = 0.01%).
Rounding is ROUND_HALF_UP via Decimal so results are deterministic
and identical across databases.
"""

from __future__ import annotations

import calendar
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import ROUND_HALF_UP, Decimal


def _aware(dt: datetime) -> datetime:
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)


def add_months(dt: datetime, months: int) -> datetime:
    """Add calendar months, clamping the day to the target month's length."""
    month_index = dt.month - 1 + months
    year = dt.year + month_index // 12
    month = month_index % 12 + 1
    day = min(dt.day, calendar.monthrange(year, month)[1])
    return dt.replace(year=year, month=month, day=day)


def _round_cents(value: Decimal) -> int:
    return int(value.quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def compute_tax(subtotal_cents: int, tax_rate_bps: int) -> int:
    if subtotal_cents <= 0 or tax_rate_bps <= 0:
        return 0
    return _round_cents(
        Decimal(subtotal_cents) * Decimal(tax_rate_bps) / Decimal(10_000)
    )


@dataclass(frozen=True)
class Proration:
    credit_cents: int  # unused portion of the old plan
    charge_cents: int  # remaining portion of the new plan
    net_cents: int  # charge - credit (negative means credit owed to customer)

    @property
    def is_downgrade(self) -> bool:
        return self.net_cents < 0


def prorate(
    old_price_cents: int,
    new_price_cents: int,
    period_start: datetime,
    period_end: datetime,
    change_at: datetime,
) -> Proration:
    """Prorate a mid-period plan change.

    remaining/total is computed on exact seconds, then each side is
    rounded half-up independently. `change_at` outside the period is
    rejected so callers cannot silently prorate the wrong window.
    """
    period_start, period_end, change_at = (
        _aware(period_start),
        _aware(period_end),
        _aware(change_at),
    )
    if not (period_start <= change_at < period_end):
        raise ValueError("change_at must be inside [period_start, period_end)")
    total_seconds = Decimal(str((period_end - period_start).total_seconds()))
    remaining_seconds = Decimal(str((period_end - change_at).total_seconds()))
    if total_seconds <= 0:
        raise ValueError("period_end must be after period_start")
    ratio = remaining_seconds / total_seconds
    credit = _round_cents(Decimal(old_price_cents) * ratio)
    charge = _round_cents(Decimal(new_price_cents) * ratio)
    return Proration(
        credit_cents=credit, charge_cents=charge, net_cents=charge - credit
    )
