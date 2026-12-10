"""Trial lifecycle (item 5) and invoice period validation (item 6)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import func, select

from app import services
from app.models import Invoice, Subscription

START = datetime(2026, 1, 1, tzinfo=UTC)


def _setup(db_session, trial_days=0, start=START):
    customer, _ = services.create_customer(db_session, "t@example.com", "T")
    plan = services.create_plan(db_session, "basic", "Basic", 3000, 1, 0)
    sub = services.create_subscription(
        db_session, customer, plan, start, trial_days
    )
    return customer, plan, sub


# --------------------------------------------------------------- item 5


def test_trial_not_converted_before_trial_end(db_session):
    customer, _plan, sub = _setup(db_session, trial_days=14)
    summary = services.run_billing_cycle(
        db_session, customer, now=START + timedelta(days=13)
    )
    assert summary["trials_converted"] == 0
    assert db_session.scalar(select(func.count(Invoice.id))) == 0
    db_session.refresh(sub)
    assert sub.status == "trialing"


def test_trial_conversion_creates_first_invoice_at_trial_end(db_session):
    customer, _plan, sub = _setup(db_session, trial_days=14)
    summary = services.run_billing_cycle(
        db_session, customer, now=START + timedelta(days=14)
    )
    assert summary["trials_converted"] == 1
    invoice = db_session.scalar(select(Invoice))
    assert invoice.period_start == START
    assert invoice.due_date == START + timedelta(days=14)
    assert invoice.total_cents == 3000
    db_session.refresh(sub)
    # Awaiting first payment: still trialing, not yet active.
    assert sub.status == "trialing"
    # Idempotent: a second run does not duplicate or reconvert.
    summary = services.run_billing_cycle(
        db_session, customer, now=START + timedelta(days=15)
    )
    assert summary["trials_converted"] == 0
    assert db_session.scalar(select(func.count(Invoice.id))) == 1


def test_trial_first_payment_activates(db_session):
    customer, _plan, sub = _setup(db_session, trial_days=14)
    services.run_billing_cycle(
        db_session, customer, now=START + timedelta(days=14)
    )
    invoice = db_session.scalar(select(Invoice))
    services.record_payment_attempt(
        db_session, invoice, success=True, gateway_ref="gw",
        attempted_at=START + timedelta(days=14),
    )
    db_session.refresh(sub)
    assert sub.status == "active"
    assert sub.trial_end is None


def test_trial_first_payment_failure_goes_past_due(db_session):
    customer, _plan, sub = _setup(db_session, trial_days=14)
    services.run_billing_cycle(
        db_session, customer, now=START + timedelta(days=14)
    )
    invoice = db_session.scalar(select(Invoice))
    services.record_payment_attempt(
        db_session, invoice, success=False, gateway_ref="gw",
        attempted_at=START + timedelta(days=14),
    )
    db_session.refresh(sub)
    assert sub.status == "past_due"


def test_trial_expired_unpaid_cancels_after_grace(db_session):
    customer, _plan, sub = _setup(db_session, trial_days=14)
    services.run_billing_cycle(
        db_session, customer, now=START + timedelta(days=14)
    )
    # Grace is 14 days from the due date (trial_end).
    summary = services.run_billing_cycle(
        db_session, customer, now=START + timedelta(days=27)
    )
    assert summary["subscriptions_canceled"] == 0
    summary = services.run_billing_cycle(
        db_session, customer, now=START + timedelta(days=28)
    )
    assert summary["subscriptions_canceled"] == 1
    db_session.refresh(sub)
    assert sub.status == "canceled"
    invoice = db_session.scalar(select(Invoice))
    assert invoice.status == "uncollectible"


def test_trial_cancel_at_period_end_cancels_without_invoice(db_session):
    customer, _plan, sub = _setup(db_session, trial_days=14)
    services.cancel_subscription(db_session, sub, at_period_end=True)
    summary = services.run_billing_cycle(
        db_session, customer, now=START + timedelta(days=14)
    )
    assert summary["subscriptions_canceled"] == 1
    assert summary["trials_converted"] == 0
    assert db_session.scalar(select(func.count(Invoice.id))) == 0


def test_trial_longer_than_first_period_rejected(db_session):
    customer, _ = services.create_customer(db_session, "x@example.com", "X")
    plan = services.create_plan(db_session, "basic", "Basic", 3000, 1, 0)
    with pytest.raises(services.DomainError) as exc:
        services.create_subscription(db_session, customer, plan, START, 90)
    assert exc.value.status_code == 400


# --------------------------------------------------------------- item 6


def test_generate_invoice_rejects_future_period(db_session):
    _customer, _plan, sub = _setup(db_session)
    with pytest.raises(services.DomainError) as exc:
        services.generate_invoice(
            db_session, sub, datetime(2026, 2, 1, tzinfo=UTC)
        )
    assert exc.value.status_code == 400


def test_generate_invoice_rejects_period_before_start(db_session):
    _customer, _plan, sub = _setup(db_session)
    with pytest.raises(services.DomainError) as exc:
        services.generate_invoice(
            db_session, sub, datetime(2025, 12, 1, tzinfo=UTC)
        )
    assert exc.value.status_code == 400


def test_generate_invoice_rejects_misaligned_period(db_session):
    _customer, _plan, sub = _setup(db_session)
    # Advance current period to March; Feb 15 is past but misaligned.
    sub.current_period_start = datetime(2026, 3, 1, tzinfo=UTC)
    sub.current_period_end = datetime(2026, 4, 1, tzinfo=UTC)
    db_session.commit()
    with pytest.raises(services.DomainError) as exc:
        services.generate_invoice(
            db_session, sub, datetime(2026, 2, 15, tzinfo=UTC)
        )
    assert exc.value.status_code == 400


def test_generate_invoice_backfills_aligned_past_period(db_session):
    _customer, _plan, sub = _setup(db_session)
    sub.current_period_start = datetime(2026, 3, 1, tzinfo=UTC)
    sub.current_period_end = datetime(2026, 4, 1, tzinfo=UTC)
    db_session.commit()
    invoice = services.generate_invoice(
        db_session, sub, datetime(2026, 2, 1, tzinfo=UTC)
    )
    assert invoice.period_end == datetime(2026, 3, 1, tzinfo=UTC)
    # Already invoiced: returns the existing invoice, no duplicate.
    again = services.generate_invoice(
        db_session, sub, datetime(2026, 2, 1, tzinfo=UTC)
    )
    assert again.id == invoice.id


def test_generate_invoice_anchor_aligned_periods(db_session):
    start = datetime(2026, 1, 31, tzinfo=UTC)
    _customer, _plan, sub = _setup(db_session, start=start)
    sub.current_period_start = datetime(2026, 3, 31, tzinfo=UTC)
    sub.current_period_end = datetime(2026, 4, 30, tzinfo=UTC)
    db_session.commit()
    # 28 Feb is the aligned (clamped) start; 28 Mar is not.
    invoice = services.generate_invoice(
        db_session, sub, datetime(2026, 2, 28, tzinfo=UTC)
    )
    assert invoice.period_end == datetime(2026, 3, 31, tzinfo=UTC)
    with pytest.raises(services.DomainError):
        services.generate_invoice(
            db_session, sub, datetime(2026, 3, 28, tzinfo=UTC)
        )


def test_generate_invoice_canceled_subscription_rejected(db_session):
    _customer, _plan, sub = _setup(db_session)
    services.cancel_subscription(db_session, sub, at_period_end=False)
    with pytest.raises(services.DomainError) as exc:
        services.generate_invoice(db_session, sub, START)
    assert exc.value.status_code == 409
    assert db_session.get(Subscription, sub.id).status == "canceled"
