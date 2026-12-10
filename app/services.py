from __future__ import annotations

from datetime import UTC, datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app import dunning
from app.config import settings
from app.models import (
    Customer,
    Invoice,
    InvoiceLineItem,
    InvoiceStatus,
    PaymentAttempt,
    PaymentAttemptStatus,
    Plan,
    Subscription,
    SubscriptionStatus,
)
from app.pricing import Proration, add_months, compute_tax, prorate
from app.security import generate_api_key, hash_api_key


class DomainError(Exception):
    def __init__(self, message: str, status_code: int = 400) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code


def _now() -> datetime:
    return datetime.now(UTC)


# ---------------------------------------------------------------- customers


def create_customer(db: Session, email: str, name: str) -> tuple[Customer, str]:
    existing = db.scalar(select(Customer).where(Customer.email == email))
    if existing is not None:
        raise DomainError("customer with this email already exists", 409)
    api_key = generate_api_key()
    customer = Customer(
        email=email,
        name=name,
        api_key_hash=hash_api_key(api_key),
        credit_balance_cents=0,
        created_at=_now(),
    )
    db.add(customer)
    db.commit()
    db.refresh(customer)
    return customer, api_key


def authenticate(db: Session, api_key: str) -> Customer | None:
    customer = db.scalar(
        select(Customer).where(Customer.api_key_hash == hash_api_key(api_key))
    )
    if customer is None or customer.deleted_at is not None:
        return None
    return customer


# --------------------------------------------------------------------- plans


def create_plan(
    db: Session,
    code: str,
    name: str,
    price_cents: int,
    interval_months: int,
    tax_rate_bps: int,
) -> Plan:
    existing = db.scalar(select(Plan).where(Plan.code == code))
    if existing is not None:
        raise DomainError("plan with this code already exists", 409)
    plan = Plan(
        code=code,
        name=name,
        price_cents=price_cents,
        interval_months=interval_months,
        tax_rate_bps=tax_rate_bps,
        active=True,
        created_at=_now(),
    )
    db.add(plan)
    db.commit()
    db.refresh(plan)
    return plan


def get_plan(db: Session, plan_id: str) -> Plan:
    plan = db.get(Plan, plan_id)
    if plan is None or not plan.active:
        raise DomainError("plan not found", 404)
    return plan


# -------------------------------------------------------------- subscriptions


def create_subscription(
    db: Session,
    customer: Customer,
    plan: Plan,
    start_at: datetime | None,
    trial_days: int,
) -> Subscription:
    # One non-canceled subscription per customer, enforced in the service
    # layer (a portable partial unique index is not available on SQLite).
    existing = db.scalar(
        select(Subscription).where(
            Subscription.customer_id == customer.id,
            Subscription.status != SubscriptionStatus.CANCELED,
        )
    )
    if existing is not None:
        raise DomainError("customer already has a non-canceled subscription", 409)
    start = start_at or _now()
    period_end = add_months(start, plan.interval_months, anchor_day=start.day)
    trial_end = start + timedelta(days=trial_days) if trial_days > 0 else None
    subscription = Subscription(
        customer_id=customer.id,
        plan_id=plan.id,
        status=(
            SubscriptionStatus.TRIALING if trial_end else SubscriptionStatus.ACTIVE
        ),
        billing_anchor_day=start.day,
        current_period_start=start,
        current_period_end=period_end,
        trial_end=trial_end,
        cancel_at_period_end=False,
        created_at=_now(),
    )
    db.add(subscription)
    db.commit()
    db.refresh(subscription)
    return subscription


def get_subscription(
    db: Session, customer: Customer, subscription_id: str
) -> Subscription:
    subscription = db.get(Subscription, subscription_id)
    if subscription is None or subscription.customer_id != customer.id:
        raise DomainError("subscription not found", 404)
    return subscription


def cancel_subscription(
    db: Session, subscription: Subscription, at_period_end: bool = True
) -> Subscription:
    if subscription.status == SubscriptionStatus.CANCELED:
        raise DomainError("subscription already canceled", 409)
    if at_period_end:
        subscription.cancel_at_period_end = True
    else:
        subscription.status = SubscriptionStatus.CANCELED
        subscription.canceled_at = _now()
    db.commit()
    db.refresh(subscription)
    return subscription


def resume_subscription(db: Session, subscription: Subscription) -> Subscription:
    if subscription.status == SubscriptionStatus.CANCELED:
        raise DomainError("canceled subscription cannot be resumed", 409)
    subscription.cancel_at_period_end = False
    db.commit()
    db.refresh(subscription)
    return subscription


def preview_proration(
    subscription: Subscription, old_plan: Plan, new_plan: Plan, change_at: datetime
) -> Proration:
    return prorate(
        old_price_cents=old_plan.price_cents,
        new_price_cents=new_plan.price_cents,
        period_start=subscription.current_period_start,
        period_end=subscription.current_period_end,
        change_at=change_at,
    )


def change_plan(
    db: Session,
    subscription: Subscription,
    new_plan: Plan,
    change_at: datetime,
) -> tuple[Proration, Invoice | None]:
    """Apply a mid-period plan change.

    A positive net creates an open adjustment invoice due immediately;
    a negative net (downgrade) becomes customer credit balance applied
    to the next generated invoice. The period itself does not move.
    """
    if subscription.status == SubscriptionStatus.CANCELED:
        raise DomainError("canceled subscription cannot change plan", 409)
    if new_plan.id == subscription.plan_id:
        raise DomainError("subscription is already on this plan", 409)
    old_plan = db.get(Plan, subscription.plan_id)
    if old_plan is None:
        raise DomainError("current plan not found", 404)
    try:
        result = preview_proration(subscription, old_plan, new_plan, change_at)
    except ValueError as exc:
        raise DomainError(str(exc), 400) from exc

    customer = db.get(Customer, subscription.customer_id)
    assert customer is not None
    subscription.plan_id = new_plan.id

    adjustment_invoice: Invoice | None = None
    if result.net_cents > 0:
        tax = compute_tax(result.net_cents, new_plan.tax_rate_bps)
        adjustment_invoice = Invoice(
            subscription_id=subscription.id,
            customer_id=customer.id,
            period_start=change_at,
            period_end=subscription.current_period_end,
            subtotal_cents=result.net_cents,
            tax_cents=tax,
            credit_applied_cents=0,
            total_cents=result.net_cents + tax,
            status=InvoiceStatus.OPEN,
            due_date=_now(),
            created_at=_now(),
        )
        db.add(adjustment_invoice)
        db.flush()
        db.add(
            InvoiceLineItem(
                invoice_id=adjustment_invoice.id,
                kind="proration_charge",
                description=f"Remaining period on plan {new_plan.code}",
                amount_cents=result.charge_cents,
                created_at=_now(),
            )
        )
        db.add(
            InvoiceLineItem(
                invoice_id=adjustment_invoice.id,
                kind="proration_credit",
                description=f"Unused period on plan {old_plan.code}",
                amount_cents=-result.credit_cents,
                created_at=_now(),
            )
        )
    elif result.net_cents < 0:
        customer.credit_balance_cents += -result.net_cents

    db.commit()
    db.refresh(subscription)
    if adjustment_invoice is not None:
        db.refresh(adjustment_invoice)
    return result, adjustment_invoice


# ------------------------------------------------------------------- invoices


def generate_invoice(
    db: Session,
    subscription: Subscription,
    period_start: datetime,
) -> Invoice:
    """Idempotently generate the invoice for one subscription period.

    The (subscription_id, period_start) unique constraint is the real
    guard; a concurrent duplicate surfaces as IntegrityError and is
    converted into returning the existing invoice.
    """
    existing = db.scalar(
        select(Invoice).where(
            Invoice.subscription_id == subscription.id,
            Invoice.period_start == period_start,
        )
    )
    if existing is not None:
        return existing

    customer = db.get(Customer, subscription.customer_id)
    plan = db.get(Plan, subscription.plan_id)
    assert customer is not None and plan is not None

    period_end = add_months(
        period_start, plan.interval_months, anchor_day=subscription.billing_anchor_day
    )
    tax = compute_tax(plan.price_cents, plan.tax_rate_bps)
    gross = plan.price_cents + tax
    credit_applied = min(customer.credit_balance_cents, gross)
    customer.credit_balance_cents -= credit_applied

    invoice = Invoice(
        subscription_id=subscription.id,
        customer_id=customer.id,
        period_start=period_start,
        period_end=period_end,
        subtotal_cents=plan.price_cents,
        tax_cents=tax,
        credit_applied_cents=credit_applied,
        total_cents=gross - credit_applied,
        status=InvoiceStatus.OPEN,
        due_date=period_start,
        created_at=_now(),
    )
    db.add(invoice)
    try:
        db.flush()
    except IntegrityError:
        db.rollback()
        winner = db.scalar(
            select(Invoice).where(
                Invoice.subscription_id == subscription.id,
                Invoice.period_start == period_start,
            )
        )
        if winner is None:
            raise
        return winner
    db.add(
        InvoiceLineItem(
            invoice_id=invoice.id,
            kind="base",
            description=f"Plan {plan.code} ({plan.interval_months} month(s))",
            amount_cents=plan.price_cents,
            created_at=_now(),
        )
    )
    if credit_applied:
        db.add(
            InvoiceLineItem(
                invoice_id=invoice.id,
                kind="credit_applied",
                description="Customer credit balance applied",
                amount_cents=-credit_applied,
                created_at=_now(),
            )
        )
    db.commit()
    db.refresh(invoice)
    return invoice


def get_invoice(db: Session, customer: Customer, invoice_id: str) -> Invoice:
    invoice = db.get(Invoice, invoice_id)
    if invoice is None or invoice.customer_id != customer.id:
        raise DomainError("invoice not found", 404)
    return invoice


def record_payment_attempt(
    db: Session,
    invoice: Invoice,
    success: bool,
    gateway_ref: str | None,
    attempted_at: datetime | None = None,
) -> PaymentAttempt:
    """Record a simulated payment outcome and drive invoice/subscription state."""
    if invoice.status in (
        InvoiceStatus.PAID,
        InvoiceStatus.VOID,
        InvoiceStatus.UNCOLLECTIBLE,
    ):
        raise DomainError(f"invoice in status {invoice.status} cannot be paid", 409)
    if invoice.total_cents == 0:
        # Fully covered by credit: settle without a gateway attempt.
        invoice.status = InvoiceStatus.PAID
        invoice.paid_at = attempted_at or _now()
        attempt = PaymentAttempt(
            invoice_id=invoice.id,
            amount_cents=0,
            status=PaymentAttemptStatus.SUCCEEDED,
            gateway_ref=gateway_ref,
            attempted_at=attempted_at or _now(),
            next_retry_at=None,
        )
        db.add(attempt)
        db.commit()
        db.refresh(attempt)
        return attempt

    at = attempted_at or _now()
    subscription = db.get(Subscription, invoice.subscription_id)
    assert subscription is not None

    if success:
        attempt = PaymentAttempt(
            invoice_id=invoice.id,
            amount_cents=invoice.total_cents,
            status=PaymentAttemptStatus.SUCCEEDED,
            gateway_ref=gateway_ref,
            attempted_at=at,
            next_retry_at=None,
        )
        invoice.status = InvoiceStatus.PAID
        invoice.paid_at = at
        if subscription.status in (
            SubscriptionStatus.PAST_DUE,
            SubscriptionStatus.TRIALING,
        ):
            subscription.status = SubscriptionStatus.ACTIVE
            subscription.trial_end = None
    else:
        failed_count = (
            db.scalar(
                select(func.count(PaymentAttempt.id)).where(
                    PaymentAttempt.invoice_id == invoice.id,
                    PaymentAttempt.status == PaymentAttemptStatus.FAILED,
                )
            )
            or 0
        ) + 1
        attempt = PaymentAttempt(
            invoice_id=invoice.id,
            amount_cents=invoice.total_cents,
            status=PaymentAttemptStatus.FAILED,
            gateway_ref=gateway_ref,
            attempted_at=at,
            next_retry_at=dunning.next_retry_at(failed_count, at),
        )
        invoice.status = InvoiceStatus.OPEN
        if subscription.status in (
            SubscriptionStatus.ACTIVE,
            SubscriptionStatus.TRIALING,
        ):
            subscription.status = SubscriptionStatus.PAST_DUE

    db.add(attempt)
    db.commit()
    db.refresh(attempt)
    return attempt


# --------------------------------------------------------------- billing cycle


def run_billing_cycle(
    db: Session,
    customer: Customer,
    now: datetime | None = None,
) -> dict[str, int]:
    """Advance due subscriptions, generate invoices, mark overdue, cancel
    subscriptions past the grace period. Scoped to one customer."""
    at = now or _now()
    summary = {
        "invoices_generated": 0,
        "invoices_overdue": 0,
        "subscriptions_canceled": 0,
        "subscriptions_activated": 0,
    }
    subscriptions = list(
        db.scalars(
            select(Subscription).where(Subscription.customer_id == customer.id)
        ).all()
    )
    for subscription in subscriptions:
        if subscription.status == SubscriptionStatus.CANCELED:
            continue

        # Trial conversion: trial ended and first invoice paid -> active
        # is handled by payment attempts; here we only roll periods.
        while subscription.current_period_end <= at and subscription.status in (
            SubscriptionStatus.ACTIVE,
            SubscriptionStatus.TRIALING,
            SubscriptionStatus.PAST_DUE,
        ):
            if subscription.cancel_at_period_end:
                subscription.status = SubscriptionStatus.CANCELED
                subscription.canceled_at = at
                summary["subscriptions_canceled"] += 1
                break
            next_start = subscription.current_period_end
            before = (
                db.scalar(
                    select(func.count(Invoice.id)).where(
                        Invoice.subscription_id == subscription.id,
                        Invoice.period_start == next_start,
                    )
                )
                or 0
            )
            generate_invoice(db, subscription, next_start)
            after = (
                db.scalar(
                    select(func.count(Invoice.id)).where(
                        Invoice.subscription_id == subscription.id,
                        Invoice.period_start == next_start,
                    )
                )
                or 0
            )
            if after > before:
                summary["invoices_generated"] += 1
            subscription.current_period_start = next_start
            subscription.current_period_end = add_months(
                next_start,
                db.get(Plan, subscription.plan_id).interval_months,  # type: ignore[union-attr]
                anchor_day=subscription.billing_anchor_day,
            )
            db.commit()

        # Overdue invoices belonging to this customer
        overdue = list(
            db.scalars(
                select(Invoice).where(
                    Invoice.customer_id == customer.id,
                    Invoice.status == InvoiceStatus.OPEN,
                    Invoice.due_date < at,
                )
            ).all()
        )
        for invoice in overdue:
            invoice.status = InvoiceStatus.OVERDUE
            summary["invoices_overdue"] += 1
        if overdue:
            db.commit()

        # Grace-period cancellation for past-due subscriptions
        if subscription.status == SubscriptionStatus.PAST_DUE:
            first_failed = db.scalar(
                select(func.min(PaymentAttempt.attempted_at))
                .join(Invoice, PaymentAttempt.invoice_id == Invoice.id)
                .where(
                    Invoice.subscription_id == subscription.id,
                    PaymentAttempt.status == PaymentAttemptStatus.FAILED,
                )
            )
            if first_failed is not None and dunning.past_grace(
                first_failed, at, settings.grace_period_days
            ):
                subscription.status = SubscriptionStatus.CANCELED
                subscription.canceled_at = at
                summary["subscriptions_canceled"] += 1
                for invoice in subscription.invoices:
                    if invoice.status in (InvoiceStatus.OPEN, InvoiceStatus.OVERDUE):
                        invoice.status = InvoiceStatus.UNCOLLECTIBLE
                db.commit()

    return summary


def customer_metrics(db: Session, customer: Customer) -> dict[str, int]:
    subscriptions = list(
        db.scalars(
            select(Subscription).where(Subscription.customer_id == customer.id)
        ).all()
    )
    mrr = 0
    for sub in subscriptions:
        if sub.status in (SubscriptionStatus.ACTIVE, SubscriptionStatus.PAST_DUE):
            plan = db.get(Plan, sub.plan_id)
            if plan is not None:
                mrr += plan.price_cents // plan.interval_months
    open_total = (
        db.scalar(
            select(func.coalesce(func.sum(Invoice.total_cents), 0)).where(
                Invoice.customer_id == customer.id,
                Invoice.status.in_([InvoiceStatus.OPEN, InvoiceStatus.OVERDUE]),
            )
        )
        or 0
    )
    overdue_count = (
        db.scalar(
            select(func.count(Invoice.id)).where(
                Invoice.customer_id == customer.id,
                Invoice.status == InvoiceStatus.OVERDUE,
            )
        )
        or 0
    )
    return {
        "active_subscriptions": sum(
            1 for s in subscriptions if s.status == SubscriptionStatus.ACTIVE
        ),
        "trialing_subscriptions": sum(
            1 for s in subscriptions if s.status == SubscriptionStatus.TRIALING
        ),
        "past_due_subscriptions": sum(
            1 for s in subscriptions if s.status == SubscriptionStatus.PAST_DUE
        ),
        "mrr_cents": int(mrr),
        "open_invoices_total_cents": int(open_total),
        "overdue_invoices": int(overdue_count),
        "credit_balance_cents": customer.credit_balance_cents,
    }
