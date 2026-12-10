from __future__ import annotations

from datetime import UTC, datetime, timedelta

from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from sqlalchemy.orm.exc import StaleDataError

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


def _aware(dt: datetime) -> datetime:
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)


def _lock_customer(db: Session, customer_id: str) -> Customer | None:
    """Re-read the customer row, locking it on PostgreSQL.

    Lock order is always customer -> subscription, everywhere, so
    concurrent plan changes / invoice generations cannot deadlock.
    On SQLite ``FOR UPDATE`` is a no-op and the optimistic-locking
    ``version`` column is the guard instead.
    """
    stmt = (
        select(Customer)
        .where(Customer.id == customer_id)
        .execution_options(populate_existing=True)
    )
    if db.bind is not None and db.bind.dialect.name == "postgresql":
        stmt = stmt.with_for_update()
    return db.scalar(stmt)


def _lock_subscription(db: Session, subscription_id: str) -> Subscription | None:
    stmt = (
        select(Subscription)
        .where(Subscription.id == subscription_id)
        .execution_options(populate_existing=True)
    )
    if db.bind is not None and db.bind.dialect.name == "postgresql":
        stmt = stmt.with_for_update()
    return db.scalar(stmt)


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
    # Fast-path check for a friendly error; the real guarantee is the
    # partial unique index uq_subscriptions_one_non_canceled_per_customer
    # (status != 'canceled'), which holds under concurrent inserts on
    # both PostgreSQL and SQLite.
    existing = db.scalar(
        select(Subscription).where(
            Subscription.customer_id == customer.id,
            Subscription.status != SubscriptionStatus.CANCELED,
        )
    )
    if existing is not None:
        raise DomainError("customer already has a non-canceled subscription", 409)
    start = _aware(start_at) if start_at else _now()
    period_end = add_months(start, plan.interval_months, anchor_day=start.day)
    trial_end = start + timedelta(days=trial_days) if trial_days > 0 else None
    if trial_end is not None and trial_end > period_end:
        raise DomainError(
            "trial must end within the first billing period", 400
        )
    subscription = Subscription(
        customer_id=customer.id,
        plan_id=plan.id,
        status=(
            SubscriptionStatus.TRIALING if trial_end else SubscriptionStatus.ACTIVE
        ),
        billing_anchor_day=start.day,
        started_at=start,
        current_period_start=start,
        current_period_end=period_end,
        trial_end=trial_end,
        cancel_at_period_end=False,
        created_at=_now(),
    )
    db.add(subscription)
    try:
        db.commit()
    except IntegrityError as exc:
        # Lost the race against a concurrent creation for this customer.
        db.rollback()
        raise DomainError(
            "customer already has a non-canceled subscription", 409
        ) from exc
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
    """Apply a mid-period plan change atomically.

    A positive net creates an open adjustment invoice due immediately;
    a negative net (downgrade) becomes customer credit balance applied
    to the next generated invoice. The period itself does not move.

    Concurrency: customer and subscription rows are locked
    (``SELECT ... FOR UPDATE`` on PostgreSQL, in that order) and both
    carry an optimistic-locking ``version``. A concurrent change that
    commits first makes this one fail with 409 instead of computing
    proration/credit on stale state. Plan, credit and adjustment
    invoice commit in a single transaction.
    """
    customer = _lock_customer(db, subscription.customer_id)
    locked = _lock_subscription(db, subscription.id)
    if customer is None or locked is None:
        raise DomainError("subscription not found", 404)
    subscription = locked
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

    subscription.plan_id = new_plan.id

    adjustment_invoice: Invoice | None = None
    if result.net_cents > 0:
        tax = compute_tax(result.net_cents, new_plan.tax_rate_bps)
        gross = result.net_cents + tax
        credit_applied = min(max(customer.credit_balance_cents, 0), gross)
        customer.credit_balance_cents -= credit_applied
        adjustment_invoice = Invoice(
            subscription_id=subscription.id,
            customer_id=customer.id,
            period_start=_aware(change_at),
            period_end=subscription.current_period_end,
            subtotal_cents=result.net_cents,
            tax_cents=tax,
            credit_applied_cents=credit_applied,
            total_cents=gross - credit_applied,
            status=InvoiceStatus.OPEN,
            due_date=_now(),
            created_at=_now(),
        )
        db.add(adjustment_invoice)
        try:
            db.flush()
        except (StaleDataError, IntegrityError) as exc:
            db.rollback()
            raise DomainError(
                "subscription was modified concurrently; "
                "retry the plan change",
                409,
            ) from exc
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
        if credit_applied:
            db.add(
                InvoiceLineItem(
                    invoice_id=adjustment_invoice.id,
                    kind="credit_applied",
                    description="Customer credit balance applied",
                    amount_cents=-credit_applied,
                    created_at=_now(),
                )
            )
        if adjustment_invoice.total_cents == 0:
            _settle_credit_covered(
                db, adjustment_invoice, subscription, _now()
            )
    elif result.net_cents < 0:
        customer.credit_balance_cents += -result.net_cents

    try:
        db.commit()
    except (StaleDataError, IntegrityError) as exc:
        db.rollback()
        raise DomainError(
            "subscription was modified concurrently; retry the plan change",
            409,
        ) from exc
    db.refresh(subscription)
    if adjustment_invoice is not None:
        db.refresh(adjustment_invoice)
    return result, adjustment_invoice


# ------------------------------------------------------------------- invoices


def _aligned_period_starts(
    subscription: Subscription, plan: Plan
) -> list[datetime]:
    """Every legitimate period start up to the current period.

    Periods are anchored at ``started_at`` and step by the plan
    interval, always computed from the persisted billing anchor day
    (item 1), so 31 Jan -> 28 Feb -> 31 Mar are the aligned starts.
    """
    starts: list[datetime] = []
    step = 0
    while step <= 1200:  # 100 years of monthly periods; sanity cap
        candidate = add_months(
            subscription.started_at,
            step * plan.interval_months,
            anchor_day=subscription.billing_anchor_day,
        )
        if candidate > subscription.current_period_start:
            break
        starts.append(candidate)
        step += 1
    return starts


def _validate_period_start(
    subscription: Subscription, plan: Plan, period_start: datetime
) -> None:
    """Reject arbitrary invoice periods (item 6).

    Allowed: the current period and earlier aligned periods back to
    ``started_at`` (backfilling a missed period). Rejected: future
    periods (the billing cycle generates those when they come due),
    periods before the subscription started, and dates that are not
    aligned to the subscription's anchored cycle. An already-invoiced
    period never reaches here: it returns the existing invoice.
    """
    if subscription.status == SubscriptionStatus.CANCELED:
        raise DomainError(
            "canceled subscription cannot generate invoices", 409
        )
    if period_start < subscription.started_at:
        raise DomainError(
            "period_start is before the subscription started", 400
        )
    if period_start > subscription.current_period_start:
        raise DomainError(
            "period_start is a future period; the billing cycle "
            "generates it when it comes due",
            400,
        )
    if period_start not in _aligned_period_starts(subscription, plan):
        raise DomainError(
            "period_start is not aligned to the subscription billing cycle",
            400,
        )


def _maybe_activate(db: Session, subscription: Subscription) -> None:
    """Activate a trialing/past_due subscription once nothing is owed."""
    if subscription.status not in (
        SubscriptionStatus.TRIALING,
        SubscriptionStatus.PAST_DUE,
    ):
        return
    still_owed = db.scalar(
        select(func.count(Invoice.id)).where(
            Invoice.subscription_id == subscription.id,
            Invoice.status.in_([InvoiceStatus.OPEN, InvoiceStatus.OVERDUE]),
            Invoice.total_cents > 0,
        )
    )
    if not still_owed:
        subscription.status = SubscriptionStatus.ACTIVE
        subscription.trial_end = None


def _settle_credit_covered(
    db: Session, invoice: Invoice, subscription: Subscription, at: datetime
) -> None:
    """Settle a zero-total invoice covered by credit, no gateway call.

    The settlement is recorded as a succeeded zero-amount attempt with
    ``gateway_ref="credit_balance"`` so the audit trail says plainly
    that credit, not a card charge, paid this invoice. It never
    enters dunning: dispatch only claims invoices with total > 0.
    Caller commits.
    """
    invoice.status = InvoiceStatus.PAID
    invoice.paid_at = at
    db.add(
        PaymentAttempt(
            invoice_id=invoice.id,
            amount_cents=0,
            status=PaymentAttemptStatus.SUCCEEDED,
            gateway_ref="credit_balance",
            attempted_at=at,
            next_retry_at=None,
        )
    )
    db.flush()
    _maybe_activate(db, subscription)


def generate_invoice(
    db: Session,
    subscription: Subscription,
    period_start: datetime,
) -> Invoice:
    """Idempotently generate the invoice for one subscription period.

    ``period_start`` is validated against the subscription cycle
    (see ``_validate_period_start``); an already-invoiced period
    returns the existing invoice unchanged.
    """
    period_start = _aware(period_start)
    existing = db.scalar(
        select(Invoice).where(
            Invoice.subscription_id == subscription.id,
            Invoice.period_start == period_start,
        )
    )
    if existing is not None:
        return existing
    plan = db.get(Plan, subscription.plan_id)
    assert plan is not None
    _validate_period_start(subscription, plan, period_start)
    return _generate_invoice(db, subscription, period_start)


def _generate_invoice(
    db: Session,
    subscription: Subscription,
    period_start: datetime,
    due_date: datetime | None = None,
) -> Invoice:
    """Generate without period validation (billing-cycle internal use).

    The (subscription_id, period_start) unique constraint is the real
    guard against duplicates. Credit balance is consumed under the
    customer row lock (PostgreSQL) / optimistic version (SQLite):
    if a concurrent generation for another period spends the shared
    balance first, this attempt rolls back and retries on fresh
    state, so credit is never applied twice or driven negative.
    """
    period_start = _aware(period_start)
    for _attempt in range(5):
        existing = db.scalar(
            select(Invoice).where(
                Invoice.subscription_id == subscription.id,
                Invoice.period_start == period_start,
            )
        )
        if existing is not None:
            return existing

        customer = _lock_customer(db, subscription.customer_id)
        locked = _lock_subscription(db, subscription.id)
        assert customer is not None and locked is not None
        subscription = locked
        plan = db.get(Plan, subscription.plan_id)
        assert plan is not None

        period_end = add_months(
            period_start,
            plan.interval_months,
            anchor_day=subscription.billing_anchor_day,
        )
        tax = compute_tax(plan.price_cents, plan.tax_rate_bps)
        gross = plan.price_cents + tax
        credit_applied = min(max(customer.credit_balance_cents, 0), gross)
        customer.credit_balance_cents -= credit_applied

        if due_date is not None:
            invoice_due = _aware(due_date)
        elif (
            subscription.status == SubscriptionStatus.TRIALING
            and subscription.trial_end is not None
            and period_start == subscription.started_at
        ):
            # First invoice of a trial: due when the trial ends.
            invoice_due = subscription.trial_end
        else:
            invoice_due = period_start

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
            due_date=invoice_due,
            created_at=_now(),
        )
        db.add(invoice)
        try:
            db.flush()
        except StaleDataError:
            db.rollback()
            db.expire_all()
            continue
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
        if invoice.total_cents == 0:
            # Fully covered by credit (or a zero-price plan): settle
            # now, without a gateway attempt or dunning.
            _settle_credit_covered(db, invoice, subscription, _now())
        try:
            db.commit()
        except (StaleDataError, IntegrityError):
            # Shared credit balance (or the period itself) was taken by
            # a concurrent transaction; retry on fresh state.
            db.rollback()
            db.expire_all()
            continue
        db.refresh(invoice)
        return invoice
    raise DomainError(
        "invoice generation kept conflicting with concurrent updates", 409
    )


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
    pending_claim = db.scalar(
        select(PaymentAttempt.id).where(
            PaymentAttempt.invoice_id == invoice.id,
            PaymentAttempt.status == PaymentAttemptStatus.PENDING,
        )
    )
    if pending_claim is not None:
        raise DomainError(
            "a payment attempt is already in flight for this invoice", 409
        )
    if invoice.total_cents == 0:
        # Fully covered by credit: settle without a gateway attempt.
        invoice.status = InvoiceStatus.PAID
        invoice.paid_at = attempted_at or _now()
        subscription = db.get(Subscription, invoice.subscription_id)
        if subscription is not None and subscription.status in (
            SubscriptionStatus.PAST_DUE,
            SubscriptionStatus.TRIALING,
        ):
            subscription.status = SubscriptionStatus.ACTIVE
            subscription.trial_end = None
        attempt = PaymentAttempt(
            invoice_id=invoice.id,
            amount_cents=0,
            status=PaymentAttemptStatus.SUCCEEDED,
            gateway_ref=gateway_ref or "credit_balance",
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
        "trials_converted": 0,
    }
    subscriptions = list(
        db.scalars(
            select(Subscription).where(Subscription.customer_id == customer.id)
        ).all()
    )
    for subscription in subscriptions:
        if subscription.status == SubscriptionStatus.CANCELED:
            continue

        # Trial lifecycle (item 5): when trial_end is reached, the
        # first invoice is created for the initial period, due at
        # trial_end. The subscription stays `trialing` until that
        # invoice is paid (-> active, in record_payment_attempt /
        # dunning dispatcher) or a payment fails (-> past_due).
        # cancel_at_period_end during trial cancels at trial_end with
        # no invoice. A trial invoice left unpaid past the grace
        # period cancels the subscription (below).
        if (
            subscription.status == SubscriptionStatus.TRIALING
            and subscription.trial_end is not None
            and subscription.trial_end <= at
        ):
            if subscription.cancel_at_period_end:
                subscription.status = SubscriptionStatus.CANCELED
                subscription.canceled_at = at
                summary["subscriptions_canceled"] += 1
                db.commit()
                continue
            before = (
                db.scalar(
                    select(func.count(Invoice.id)).where(
                        Invoice.subscription_id == subscription.id,
                        Invoice.period_start == subscription.started_at,
                    )
                )
                or 0
            )
            _generate_invoice(
                db,
                subscription,
                subscription.started_at,
                due_date=subscription.trial_end,
            )
            db.refresh(subscription)
            if before == 0:
                summary["invoices_generated"] += 1
                summary["trials_converted"] += 1

        # Periods only roll for active/past_due: a trialing
        # subscription awaiting its first payment does not accrue
        # further periods.
        while subscription.current_period_end <= at and subscription.status in (
            SubscriptionStatus.ACTIVE,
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
            _generate_invoice(db, subscription, next_start)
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

        # Legacy zero-total invoices (generated before credit
        # settlement existed) settle here instead of going overdue.
        for invoice in db.scalars(
            select(Invoice).where(
                Invoice.customer_id == customer.id,
                Invoice.status.in_(
                    [InvoiceStatus.OPEN, InvoiceStatus.OVERDUE]
                ),
                Invoice.total_cents == 0,
            )
        ).all():
            sub = db.get(Subscription, invoice.subscription_id)
            if sub is not None:
                _settle_credit_covered(db, invoice, sub, at)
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

        # Trial expired and first invoice never paid (no attempt, or
        # attempts exhausted): cancel once past grace from due date.
        if subscription.status == SubscriptionStatus.TRIALING:
            first_invoice = db.scalar(
                select(Invoice)
                .where(Invoice.subscription_id == subscription.id)
                .order_by(Invoice.period_start)
                .limit(1)
            )
            if (
                first_invoice is not None
                and first_invoice.status
                in (InvoiceStatus.OPEN, InvoiceStatus.OVERDUE)
                and dunning.past_grace(
                    first_invoice.due_date, at, settings.grace_period_days
                )
            ):
                subscription.status = SubscriptionStatus.CANCELED
                subscription.canceled_at = at
                summary["subscriptions_canceled"] += 1
                first_invoice.status = InvoiceStatus.UNCOLLECTIBLE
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


# ----------------------------------------------------------- dunning executor


def _latest_attempt(db: Session, invoice_id: str) -> PaymentAttempt | None:
    return db.scalar(
        select(PaymentAttempt)
        .where(PaymentAttempt.invoice_id == invoice_id)
        .order_by(PaymentAttempt.attempted_at.desc(), PaymentAttempt.id.desc())
        .limit(1)
    )


def _claim_retry(
    db: Session, invoice: Invoice, at: datetime, claim_ttl: timedelta
) -> tuple[PaymentAttempt, bool] | None:
    """Atomically claim one due retry. Returns (attempt, reclaimed).

    The claim is a pending PaymentAttempt row; the partial unique
    index (one pending per invoice) makes concurrent dispatchers
    collide in the database, not in application code. A pending claim
    older than ``claim_ttl`` (crashed dispatcher) is reclaimed with a
    conditional update on its token, so only one reclaimer wins.
    """
    import uuid as _uuid

    token = str(_uuid.uuid4())
    latest = _latest_attempt(db, invoice.id)
    # Idempotency key for this logical charge. Reclaiming a stale
    # claim reuses the crashed attempt's key (the gateway may already
    # have charged it). A retry after an unknown-outcome error also
    # reuses that attempt's key, for the same reason. Only a retry
    # after a definite decline gets a fresh key.
    reuse_key = None
    if latest is not None and latest.idempotency_key and (
        latest.status == PaymentAttemptStatus.PENDING
        or latest.failure_reason is not None
    ):
        reuse_key = latest.idempotency_key
    if latest is not None and latest.status == PaymentAttemptStatus.PENDING:
        claimed_at = latest.claimed_at
        if claimed_at is not None and claimed_at > at - claim_ttl:
            return None  # another dispatcher is on it
        stmt = (
            update(PaymentAttempt)
            .where(
                PaymentAttempt.id == latest.id,
                PaymentAttempt.status == PaymentAttemptStatus.PENDING,
                PaymentAttempt.claim_token == latest.claim_token,
            )
            .values(
                claim_token=token,
                claimed_at=at,
                attempted_at=at,
                idempotency_key=reuse_key or str(_uuid.uuid4()),
            )
        )
        result = db.execute(stmt)
        if result.rowcount != 1:
            db.rollback()
            return None
        db.commit()
        db.refresh(latest)
        return latest, True

    attempt = PaymentAttempt(
        invoice_id=invoice.id,
        amount_cents=invoice.total_cents,
        status=PaymentAttemptStatus.PENDING,
        gateway_ref=None,
        attempted_at=at,
        next_retry_at=None,
        claimed_at=at,
        claim_token=token,
        idempotency_key=reuse_key or str(_uuid.uuid4()),
    )
    db.add(attempt)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        return None  # lost the claim race
    db.refresh(attempt)
    return attempt, False


def _finalize_retry(
    db: Session,
    attempt_id: str,
    claim_token: str | None,
    *,
    success: bool,
    gateway_ref: str,
    at: datetime,
    failure_reason: str | None = None,
) -> bool:
    """Record a claimed attempt's outcome; False if the claim was lost."""
    for _try in range(3):
        attempt = db.get(PaymentAttempt, attempt_id)
        if attempt is None:
            return False
        invoice = db.get(Invoice, attempt.invoice_id)
        assert invoice is not None
        subscription = _lock_subscription(db, invoice.subscription_id)
        assert subscription is not None

        failed_count = (
            db.scalar(
                select(func.count(PaymentAttempt.id)).where(
                    PaymentAttempt.invoice_id == invoice.id,
                    PaymentAttempt.status == PaymentAttemptStatus.FAILED,
                )
            )
            or 0
        ) + (0 if success else 1)
        next_retry = (
            None if success else dunning.next_retry_at(failed_count, at)
        )
        result = db.execute(
            update(PaymentAttempt)
            .where(
                PaymentAttempt.id == attempt_id,
                PaymentAttempt.status == PaymentAttemptStatus.PENDING,
                PaymentAttempt.claim_token == claim_token,
            )
            .values(
                status=(
                    PaymentAttemptStatus.SUCCEEDED
                    if success
                    else PaymentAttemptStatus.FAILED
                ),
                gateway_ref=gateway_ref,
                next_retry_at=next_retry,
                failure_reason=failure_reason,
            )
        )
        if result.rowcount != 1:
            db.rollback()
            return False
        if success:
            invoice.status = InvoiceStatus.PAID
            invoice.paid_at = at
            if subscription.status in (
                SubscriptionStatus.PAST_DUE,
                SubscriptionStatus.TRIALING,
            ):
                subscription.status = SubscriptionStatus.ACTIVE
                subscription.trial_end = None
        else:
            invoice.status = (
                InvoiceStatus.OVERDUE
                if invoice.due_date < at
                else InvoiceStatus.OPEN
            )
            if subscription.status in (
                SubscriptionStatus.ACTIVE,
                SubscriptionStatus.TRIALING,
            ):
                subscription.status = SubscriptionStatus.PAST_DUE
        try:
            db.commit()
        except StaleDataError:
            db.rollback()
            db.expire_all()
            continue
        return True
    return False


def dispatch_due_retries(
    db: Session,
    gateway,
    now: datetime | None = None,
    customer_id: str | None = None,
    claim_ttl: timedelta = timedelta(minutes=15),
    limit: int = 100,
) -> dict[str, int]:
    """Execute due dunning retries through ``gateway`` (item 4).

    Scheduling (``next_retry_at`` from the [1, 3, 5, 7, 10] day
    backoff) is separate from execution: this dispatcher only claims
    retries whose ``next_retry_at`` has arrived, never earlier, and
    stops when the schedule is exhausted (``next_retry_at is None``).
    Each claim is committed before the gateway call, the outcome is
    recorded on the attempt row, and any gateway exception is
    recorded as a failed attempt (with ``failure_reason``) with the
    next backoff step, so nothing is left wedged in ``pending``.
    The claim persists an idempotency key before the gateway call;
    reclaiming a stale claim or retrying after an unknown-outcome
    error reuses that key, so an ambiguous charge (gateway charged,
    response lost) is never debited twice by a gateway that honors
    idempotency keys.
    """
    from app.gateway import ChargeRequest

    at = _aware(now) if now else _now()
    summary = {
        "due": 0,
        "claimed": 0,
        "reclaimed": 0,
        "succeeded": 0,
        "failed": 0,
        "errors": 0,
        "skipped": 0,
    }
    due_invoice_ids = list(
        db.scalars(
            select(Invoice.id)
            .join(PaymentAttempt, PaymentAttempt.invoice_id == Invoice.id)
            .where(
                Invoice.status.in_([InvoiceStatus.OPEN, InvoiceStatus.OVERDUE]),
                Invoice.total_cents > 0,
                PaymentAttempt.status == PaymentAttemptStatus.FAILED,
                PaymentAttempt.next_retry_at.is_not(None),
                PaymentAttempt.next_retry_at <= at,
                *(
                    [Invoice.customer_id == customer_id]
                    if customer_id
                    else []
                ),
            )
            .distinct()
            .limit(limit)
        ).all()
    )
    # Also surface invoices whose claim went stale (crashed dispatcher)
    # even though their latest attempt is pending, not failed.
    stale_invoice_ids = list(
        db.scalars(
            select(Invoice.id)
            .join(PaymentAttempt, PaymentAttempt.invoice_id == Invoice.id)
            .where(
                Invoice.status.in_([InvoiceStatus.OPEN, InvoiceStatus.OVERDUE]),
                Invoice.total_cents > 0,
                PaymentAttempt.status == PaymentAttemptStatus.PENDING,
                PaymentAttempt.claimed_at.is_not(None),
                PaymentAttempt.claimed_at <= at - claim_ttl,
                *(
                    [Invoice.customer_id == customer_id]
                    if customer_id
                    else []
                ),
            )
            .distinct()
            .limit(limit)
        ).all()
    )
    for invoice_id in dict.fromkeys([*due_invoice_ids, *stale_invoice_ids]):
        invoice = db.get(Invoice, invoice_id)
        if invoice is None:
            continue
        latest = _latest_attempt(db, invoice_id)
        if latest is None:
            continue
        if latest.status == PaymentAttemptStatus.SUCCEEDED:
            continue
        if latest.status == PaymentAttemptStatus.FAILED and (
            latest.next_retry_at is None or latest.next_retry_at > at
        ):
            continue  # exhausted, or not due yet (a newer failure won)
        summary["due"] += 1

        claim = _claim_retry(db, invoice, at, claim_ttl)
        if claim is None:
            summary["skipped"] += 1
            continue
        attempt, reclaimed = claim
        summary["claimed"] += 1
        summary["reclaimed"] += int(reclaimed)
        attempt_id, token = attempt.id, attempt.claim_token
        request = ChargeRequest(
            invoice_id=invoice.id,
            customer_id=invoice.customer_id,
            subscription_id=invoice.subscription_id,
            amount_cents=invoice.total_cents,
            idempotency_key=attempt.idempotency_key or "",
        )

        failure_reason = None
        try:
            result = gateway.charge(request)
            success, ref = result.success, result.gateway_ref
        except Exception as exc:  # noqa: BLE001 - see below
            # Any gateway blow-up, not just GatewayError: a bug, a
            # timeout type we did not model, a serialization error.
            # The outcome is unknown (the charge may have happened),
            # so the attempt is recorded failed with the error and
            # the next backoff, the claim is released by finalizing,
            # and the retry reuses this attempt's idempotency key so
            # the gateway cannot debit twice. Nothing stays pending
            # and one bad invoice does not stop the rest of the run.
            # BaseException (KeyboardInterrupt/SystemExit) is not
            # caught: the claim then expires via TTL and is reclaimed
            # with the same idempotency key.
            summary["errors"] += 1
            success = False
            failure_reason = f"{type(exc).__name__}: {exc}"[:300]
            ref = f"error:{failure_reason}"[:200]
        if _finalize_retry(
            db,
            attempt_id,
            token,
            success=success,
            gateway_ref=ref,
            at=at,
            failure_reason=failure_reason,
        ):
            summary["succeeded" if success else "failed"] += 1
        else:
            summary["skipped"] += 1
    return summary
