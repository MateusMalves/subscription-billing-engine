from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field, field_validator


def _ensure_aware(value: datetime) -> datetime:
    if value.tzinfo is None:
        raise ValueError("datetimes must include a timezone offset")
    return value


class CustomerCreate(BaseModel):
    email: str = Field(min_length=3, max_length=320)
    name: str = Field(min_length=1, max_length=200)


class CustomerOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    email: str
    name: str
    credit_balance_cents: int
    version: int = 1
    created_at: datetime


class CustomerCreatedOut(CustomerOut):
    api_key: str  # plaintext, returned only once


class PlanCreate(BaseModel):
    code: str = Field(min_length=1, max_length=64, pattern=r"^[a-z0-9_-]+$")
    name: str = Field(min_length=1, max_length=200)
    price_cents: int = Field(ge=0)
    interval_months: int = Field(default=1, ge=1, le=12)
    tax_rate_bps: int = Field(default=0, ge=0, le=10_000)


class PlanOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    code: str
    name: str
    price_cents: int
    interval_months: int
    tax_rate_bps: int
    active: bool


class SubscriptionCreate(BaseModel):
    plan_id: str
    start_at: datetime | None = None
    trial_days: int = Field(default=0, ge=0, le=90)

    _aware = field_validator("start_at", mode="after")(_ensure_aware)


class ChangePlanRequest(BaseModel):
    new_plan_id: str
    change_at: datetime

    _aware = field_validator("change_at", mode="after")(_ensure_aware)


class ProrationOut(BaseModel):
    credit_cents: int
    charge_cents: int
    net_cents: int
    is_downgrade: bool
    adjustment_invoice_id: str | None = None
    credit_balance_cents: int | None = None


class SubscriptionOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    customer_id: str
    plan_id: str
    status: str
    billing_anchor_day: int
    started_at: datetime
    version: int = 1
    current_period_start: datetime
    current_period_end: datetime
    trial_end: datetime | None
    cancel_at_period_end: bool
    canceled_at: datetime | None


class LineItemOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    kind: str
    description: str
    amount_cents: int


class InvoiceOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    subscription_id: str
    customer_id: str
    period_start: datetime
    period_end: datetime
    subtotal_cents: int
    tax_cents: int
    credit_applied_cents: int
    total_cents: int
    status: str
    due_date: datetime
    paid_at: datetime | None
    line_items: list[LineItemOut] = []


class PaymentAttemptCreate(BaseModel):
    """Simulated gateway outcome for demos/tests (no real gateway call)."""

    success: bool
    gateway_ref: str | None = Field(default=None, max_length=200)
    attempted_at: datetime | None = None

    _aware = field_validator("attempted_at", mode="after")(
        lambda v: _ensure_aware(v) if v is not None else v
    )


class PaymentAttemptOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    invoice_id: str
    amount_cents: int
    status: str
    gateway_ref: str | None
    attempted_at: datetime
    next_retry_at: datetime | None
    claimed_at: datetime | None = None
    idempotency_key: str | None = None
    failure_reason: str | None = None


class BillingRunOut(BaseModel):
    invoices_generated: int
    invoices_overdue: int
    subscriptions_canceled: int
    subscriptions_activated: int
    trials_converted: int = 0


class DunningRunOut(BaseModel):
    due: int
    claimed: int
    reclaimed: int
    succeeded: int
    failed: int
    errors: int
    skipped: int


class MetricsOut(BaseModel):
    active_subscriptions: int
    trialing_subscriptions: int
    past_due_subscriptions: int
    mrr_cents: int
    open_invoices_total_cents: int
    overdue_invoices: int
    credit_balance_cents: int
