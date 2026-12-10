from __future__ import annotations

from datetime import datetime

from fastapi import APIRouter, Depends, Header, HTTPException, Query
from sqlalchemy import select
from sqlalchemy.orm import Session

from app import services
from app.db import get_db
from app.models import Customer, Invoice, Subscription
from app.schemas import (
    BillingRunOut,
    ChangePlanRequest,
    CustomerCreate,
    CustomerCreatedOut,
    CustomerOut,
    DunningRunOut,
    InvoiceOut,
    MetricsOut,
    PaymentAttemptCreate,
    PaymentAttemptOut,
    PlanCreate,
    PlanOut,
    ProrationOut,
    SubscriptionCreate,
    SubscriptionOut,
)

router = APIRouter()


def _domain(exc: services.DomainError) -> HTTPException:
    return HTTPException(status_code=exc.status_code, detail=exc.message)


def get_current_customer(
    db: Session = Depends(get_db),
    x_api_key: str | None = Header(default=None, alias="X-API-Key"),
) -> Customer:
    if not x_api_key:
        raise HTTPException(status_code=401, detail="missing X-API-Key header")
    customer = services.authenticate(db, x_api_key)
    if customer is None:
        raise HTTPException(status_code=401, detail="invalid API key")
    return customer


@router.get("/health")
def health() -> dict:
    return {"status": "ok"}


# ------------------------------------------------------------------ customers


@router.post("/customers", response_model=CustomerCreatedOut, status_code=201)
def create_customer(payload: CustomerCreate, db: Session = Depends(get_db)):
    """Bootstrap endpoint (demo only): creates a customer and returns the
    plaintext API key once. See README limitations."""
    try:
        customer, api_key = services.create_customer(db, payload.email, payload.name)
    except services.DomainError as exc:
        raise _domain(exc) from exc
    return CustomerCreatedOut(
        id=customer.id,
        email=customer.email,
        name=customer.name,
        credit_balance_cents=customer.credit_balance_cents,
        created_at=customer.created_at,
        api_key=api_key,
    )


@router.get("/customers/me", response_model=CustomerOut)
def me(customer: Customer = Depends(get_current_customer)):
    return customer


# ---------------------------------------------------------------------- plans


@router.post("/plans", response_model=PlanOut, status_code=201)
def create_plan(
    payload: PlanCreate,
    db: Session = Depends(get_db),
    _customer: Customer = Depends(get_current_customer),
):
    try:
        return services.create_plan(
            db,
            payload.code,
            payload.name,
            payload.price_cents,
            payload.interval_months,
            payload.tax_rate_bps,
        )
    except services.DomainError as exc:
        raise _domain(exc) from exc


@router.get("/plans", response_model=list[PlanOut])
def list_plans(
    db: Session = Depends(get_db),
    _customer: Customer = Depends(get_current_customer),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
):
    from app.models import Plan

    return list(
        db.scalars(
            select(Plan).where(Plan.active.is_(True)).limit(limit).offset(offset)
        ).all()
    )


# --------------------------------------------------------------- subscriptions


@router.post("/subscriptions", response_model=SubscriptionOut, status_code=201)
def create_subscription(
    payload: SubscriptionCreate,
    db: Session = Depends(get_db),
    customer: Customer = Depends(get_current_customer),
):
    try:
        plan = services.get_plan(db, payload.plan_id)
        return services.create_subscription(
            db, customer, plan, payload.start_at, payload.trial_days
        )
    except services.DomainError as exc:
        raise _domain(exc) from exc


@router.get("/subscriptions", response_model=list[SubscriptionOut])
def list_subscriptions(
    db: Session = Depends(get_db),
    customer: Customer = Depends(get_current_customer),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
):
    return list(
        db.scalars(
            select(Subscription)
            .where(Subscription.customer_id == customer.id)
            .limit(limit)
            .offset(offset)
        ).all()
    )


@router.get("/subscriptions/{subscription_id}", response_model=SubscriptionOut)
def get_subscription(
    subscription_id: str,
    db: Session = Depends(get_db),
    customer: Customer = Depends(get_current_customer),
):
    try:
        return services.get_subscription(db, customer, subscription_id)
    except services.DomainError as exc:
        raise _domain(exc) from exc


@router.post(
    "/subscriptions/{subscription_id}/change-plan", response_model=ProrationOut
)
def change_plan(
    subscription_id: str,
    payload: ChangePlanRequest,
    db: Session = Depends(get_db),
    customer: Customer = Depends(get_current_customer),
):
    try:
        subscription = services.get_subscription(db, customer, subscription_id)
        new_plan = services.get_plan(db, payload.new_plan_id)
        result, invoice = services.change_plan(
            db, subscription, new_plan, payload.change_at
        )
    except services.DomainError as exc:
        raise _domain(exc) from exc
    return ProrationOut(
        credit_cents=result.credit_cents,
        charge_cents=result.charge_cents,
        net_cents=result.net_cents,
        is_downgrade=result.is_downgrade,
        adjustment_invoice_id=invoice.id if invoice else None,
        credit_balance_cents=customer.credit_balance_cents,
    )


@router.post("/subscriptions/{subscription_id}/cancel", response_model=SubscriptionOut)
def cancel_subscription(
    subscription_id: str,
    at_period_end: bool = Query(default=True),
    db: Session = Depends(get_db),
    customer: Customer = Depends(get_current_customer),
):
    try:
        subscription = services.get_subscription(db, customer, subscription_id)
        return services.cancel_subscription(db, subscription, at_period_end)
    except services.DomainError as exc:
        raise _domain(exc) from exc


@router.post("/subscriptions/{subscription_id}/resume", response_model=SubscriptionOut)
def resume_subscription(
    subscription_id: str,
    db: Session = Depends(get_db),
    customer: Customer = Depends(get_current_customer),
):
    try:
        subscription = services.get_subscription(db, customer, subscription_id)
        return services.resume_subscription(db, subscription)
    except services.DomainError as exc:
        raise _domain(exc) from exc


# ------------------------------------------------------------------- invoices


@router.post(
    "/subscriptions/{subscription_id}/invoices/generate", response_model=InvoiceOut
)
def generate_invoice(
    subscription_id: str,
    period_start: datetime = Query(...),
    db: Session = Depends(get_db),
    customer: Customer = Depends(get_current_customer),
):
    try:
        subscription = services.get_subscription(db, customer, subscription_id)
        return services.generate_invoice(db, subscription, period_start)
    except services.DomainError as exc:
        raise _domain(exc) from exc


@router.get("/invoices", response_model=list[InvoiceOut])
def list_invoices(
    db: Session = Depends(get_db),
    customer: Customer = Depends(get_current_customer),
    status: str | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
):
    query = select(Invoice).where(Invoice.customer_id == customer.id)
    if status:
        query = query.where(Invoice.status == status)
    return list(db.scalars(query.limit(limit).offset(offset)).all())


@router.get("/invoices/{invoice_id}", response_model=InvoiceOut)
def get_invoice(
    invoice_id: str,
    db: Session = Depends(get_db),
    customer: Customer = Depends(get_current_customer),
):
    try:
        return services.get_invoice(db, customer, invoice_id)
    except services.DomainError as exc:
        raise _domain(exc) from exc


@router.post(
    "/invoices/{invoice_id}/payment-attempts",
    response_model=PaymentAttemptOut,
    status_code=201,
)
def record_payment_attempt(
    invoice_id: str,
    payload: PaymentAttemptCreate,
    db: Session = Depends(get_db),
    customer: Customer = Depends(get_current_customer),
):
    try:
        invoice = services.get_invoice(db, customer, invoice_id)
        return services.record_payment_attempt(
            db, invoice, payload.success, payload.gateway_ref, payload.attempted_at
        )
    except services.DomainError as exc:
        raise _domain(exc) from exc


@router.post("/billing/run", response_model=BillingRunOut)
def billing_run(
    now: datetime | None = Query(default=None),
    db: Session = Depends(get_db),
    customer: Customer = Depends(get_current_customer),
):
    summary = services.run_billing_cycle(db, customer, now)
    return BillingRunOut(**summary)


@router.post("/billing/dunning/run", response_model=DunningRunOut)
def dunning_run(
    now: datetime | None = Query(default=None),
    success: bool = Query(default=True),
    db: Session = Depends(get_db),
    customer: Customer = Depends(get_current_customer),
):
    """Execute due dunning retries via the simulated gateway.

    ``success`` scripts the simulated outcome, mirroring the manual
    payment-attempt endpoint; no real gateway is called.
    """
    from app.gateway import SimulatedGateway

    summary = services.dispatch_due_retries(
        db, SimulatedGateway(success), now=now, customer_id=customer.id
    )
    return DunningRunOut(**summary)


@router.get("/metrics", response_model=MetricsOut)
def metrics(
    db: Session = Depends(get_db),
    customer: Customer = Depends(get_current_customer),
):
    return MetricsOut(**services.customer_metrics(db, customer))
