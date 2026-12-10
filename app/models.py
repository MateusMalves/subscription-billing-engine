from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Enum,
    ForeignKey,
    Index,
    Integer,
    String,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db import Base, UTCDateTime


def _uuid() -> str:
    return str(uuid.uuid4())


class Customer(Base):
    __tablename__ = "customers"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    email: Mapped[str] = mapped_column(String(320), unique=True, index=True)
    name: Mapped[str] = mapped_column(String(200))
    api_key_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    credit_balance_cents: Mapped[int] = mapped_column(Integer, default=0)
    # Optimistic-locking version: concurrent credit-balance updates in
    # two sessions cannot both commit on top of the same read.
    version: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime)
    deleted_at: Mapped[datetime | None] = mapped_column(
        UTCDateTime, nullable=True, default=None
    )

    __mapper_args__ = {"version_id_col": version}

    subscriptions: Mapped[list[Subscription]] = relationship(
        back_populates="customer", cascade="all, delete-orphan"
    )
    invoices: Mapped[list[Invoice]] = relationship(back_populates="customer")


class Plan(Base):
    __tablename__ = "plans"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    code: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    name: Mapped[str] = mapped_column(String(200))
    price_cents: Mapped[int] = mapped_column(Integer)
    interval_months: Mapped[int] = mapped_column(Integer, default=1)
    tax_rate_bps: Mapped[int] = mapped_column(Integer, default=0)
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime)


class SubscriptionStatus:
    TRIALING = "trialing"
    ACTIVE = "active"
    PAST_DUE = "past_due"
    PAUSED = "paused"
    CANCELED = "canceled"


class Subscription(Base):
    __tablename__ = "subscriptions"
    __table_args__ = (
        CheckConstraint(
            "billing_anchor_day BETWEEN 1 AND 31",
            name="ck_subscriptions_billing_anchor_day",
        ),
        # One non-canceled subscription per customer, enforced by the
        # database itself (partial unique index; supported by both
        # PostgreSQL and SQLite). Canceled rows are excluded, so a
        # customer can resubscribe after canceling, any number of times.
        Index(
            "uq_subscriptions_one_non_canceled_per_customer",
            "customer_id",
            unique=True,
            sqlite_where=text("status != 'canceled'"),
            postgresql_where=text("status != 'canceled'"),
        ),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    customer_id: Mapped[str] = mapped_column(ForeignKey("customers.id"), index=True)
    plan_id: Mapped[str] = mapped_column(ForeignKey("plans.id"), index=True)
    status: Mapped[str] = mapped_column(
        Enum(
            SubscriptionStatus.TRIALING,
            SubscriptionStatus.ACTIVE,
            SubscriptionStatus.PAST_DUE,
            SubscriptionStatus.PAUSED,
            SubscriptionStatus.CANCELED,
            name="subscription_status",
        ),
        default=SubscriptionStatus.ACTIVE,
    )
    # Original day of month the subscription started on (1-31). Period
    # advances are always computed from this anchor so a clamped month
    # (e.g. 31 Jan -> 28 Feb) does not drift the billing day to 28.
    billing_anchor_day: Mapped[int] = mapped_column(Integer)
    # When the subscription (and its first period) started. Period
    # validation derives the aligned period starts from this origin.
    started_at: Mapped[datetime] = mapped_column(UTCDateTime)
    # Optimistic-locking version for concurrent plan/state changes.
    version: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    current_period_start: Mapped[datetime] = mapped_column(UTCDateTime)
    current_period_end: Mapped[datetime] = mapped_column(UTCDateTime)
    trial_end: Mapped[datetime | None] = mapped_column(
        UTCDateTime, nullable=True, default=None
    )
    cancel_at_period_end: Mapped[bool] = mapped_column(Boolean, default=False)
    canceled_at: Mapped[datetime | None] = mapped_column(
        UTCDateTime, nullable=True, default=None
    )
    created_at: Mapped[datetime] = mapped_column(UTCDateTime)

    __mapper_args__ = {"version_id_col": version}

    customer: Mapped[Customer] = relationship(back_populates="subscriptions")
    plan: Mapped[Plan] = relationship()
    invoices: Mapped[list[Invoice]] = relationship(
        back_populates="subscription", cascade="all, delete-orphan"
    )


class InvoiceStatus:
    OPEN = "open"
    PAID = "paid"
    VOID = "void"
    UNCOLLECTIBLE = "uncollectible"
    OVERDUE = "overdue"


class Invoice(Base):
    __tablename__ = "invoices"
    __table_args__ = (
        UniqueConstraint(
            "subscription_id",
            "period_start",
            name="uq_invoice_subscription_period",
        ),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    subscription_id: Mapped[str] = mapped_column(
        ForeignKey("subscriptions.id"), index=True
    )
    customer_id: Mapped[str] = mapped_column(ForeignKey("customers.id"), index=True)
    period_start: Mapped[datetime] = mapped_column(UTCDateTime)
    period_end: Mapped[datetime] = mapped_column(UTCDateTime)
    subtotal_cents: Mapped[int] = mapped_column(Integer, default=0)
    tax_cents: Mapped[int] = mapped_column(Integer, default=0)
    credit_applied_cents: Mapped[int] = mapped_column(Integer, default=0)
    total_cents: Mapped[int] = mapped_column(Integer, default=0)
    status: Mapped[str] = mapped_column(
        Enum(
            InvoiceStatus.OPEN,
            InvoiceStatus.PAID,
            InvoiceStatus.VOID,
            InvoiceStatus.UNCOLLECTIBLE,
            InvoiceStatus.OVERDUE,
            name="invoice_status",
        ),
        default=InvoiceStatus.OPEN,
    )
    due_date: Mapped[datetime] = mapped_column(UTCDateTime)
    paid_at: Mapped[datetime | None] = mapped_column(
        UTCDateTime, nullable=True, default=None
    )
    created_at: Mapped[datetime] = mapped_column(UTCDateTime)

    subscription: Mapped[Subscription] = relationship(back_populates="invoices")
    customer: Mapped[Customer] = relationship(back_populates="invoices")
    line_items: Mapped[list[InvoiceLineItem]] = relationship(
        back_populates="invoice", cascade="all, delete-orphan"
    )
    payment_attempts: Mapped[list[PaymentAttempt]] = relationship(
        back_populates="invoice", cascade="all, delete-orphan"
    )


class InvoiceLineItem(Base):
    __tablename__ = "invoice_line_items"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    invoice_id: Mapped[str] = mapped_column(ForeignKey("invoices.id"), index=True)
    kind: Mapped[str] = mapped_column(String(32))
    description: Mapped[str] = mapped_column(String(300))
    amount_cents: Mapped[int] = mapped_column(Integer)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime)

    invoice: Mapped[Invoice] = relationship(back_populates="line_items")


class PaymentAttemptStatus:
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    PENDING = "pending"


class PaymentAttempt(Base):
    __tablename__ = "payment_attempts"
    __table_args__ = (
        # At most one in-flight (pending) attempt per invoice: this row
        # is the dunning dispatcher's atomic claim, so two concurrent
        # dispatchers cannot charge the same retry.
        Index(
            "uq_payment_attempts_one_pending_per_invoice",
            "invoice_id",
            unique=True,
            sqlite_where=text("status = 'pending'"),
            postgresql_where=text("status = 'pending'"),
        ),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    invoice_id: Mapped[str] = mapped_column(ForeignKey("invoices.id"), index=True)
    amount_cents: Mapped[int] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(
        Enum(
            PaymentAttemptStatus.SUCCEEDED,
            PaymentAttemptStatus.FAILED,
            PaymentAttemptStatus.PENDING,
            name="payment_attempt_status",
        ),
        default=PaymentAttemptStatus.PENDING,
    )
    gateway_ref: Mapped[str | None] = mapped_column(
        String(200), nullable=True, default=None
    )
    attempted_at: Mapped[datetime] = mapped_column(UTCDateTime)
    next_retry_at: Mapped[datetime | None] = mapped_column(
        UTCDateTime, nullable=True, default=None
    )
    # Dispatcher claim bookkeeping (pending attempts only): who claimed
    # the retry and when, so a crashed dispatcher's claim can expire
    # and be reclaimed instead of wedging the invoice forever.
    claimed_at: Mapped[datetime | None] = mapped_column(
        UTCDateTime, nullable=True, default=None
    )
    claim_token: Mapped[str | None] = mapped_column(
        String(36), nullable=True, default=None
    )
    # Stable idempotency key sent to the gateway for this logical
    # charge. It is persisted with the claim, before the gateway call,
    # and reused when a stale claim is reclaimed or when the previous
    # attempt ended in an unknown-outcome error, so a gateway that
    # honors idempotency keys never debits twice for one retry.
    idempotency_key: Mapped[str | None] = mapped_column(
        # Not unique locally: a retry after an unknown-outcome error
        # is a new attempt row carrying the same key on purpose.
        String(64), nullable=True, default=None, index=True
    )
    # Why an attempt failed when the gateway call itself blew up
    # (exception type + message, truncated). Null for plain declines.
    failure_reason: Mapped[str | None] = mapped_column(
        String(300), nullable=True, default=None
    )

    invoice: Mapped[Invoice] = relationship(back_populates="payment_attempts")
