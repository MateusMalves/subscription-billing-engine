"""Hardening round: unexpected gateway failures + ambiguous charges,
credit-covered invoice settlement, autonomous dunning worker."""

from __future__ import annotations

import threading
from datetime import UTC, datetime, timedelta

from sqlalchemy import func, select

from app import services
from app.dunning_worker import run_once, run_worker
from app.gateway import ChargeRequest, SimulatedGateway
from app.models import (
    Customer,
    Invoice,
    PaymentAttempt,
    PaymentAttemptStatus,
    Subscription,
)

START = datetime(2026, 1, 1, tzinfo=UTC)


def _setup(db, credit=0, price=3000, trial_days=0):
    customer, _ = services.create_customer(db, "h@example.com", "H")
    if credit:
        customer.credit_balance_cents = credit
        db.commit()
    plan = services.create_plan(db, "basic", "Basic", price, 1, 0)
    sub = services.create_subscription(db, customer, plan, START, trial_days)
    return customer, plan, sub


def _failed_invoice(db):
    customer, _plan, sub = _setup(db)
    invoice = services.generate_invoice(db, sub, START)
    services.record_payment_attempt(
        db, invoice, success=False, gateway_ref="gw0", attempted_at=START
    )
    return customer, sub, invoice


# ------------------------------------------------- gateway failure recovery


def test_unexpected_gateway_exception_recorded_and_retry_proceeds(db_session):
    _c, _sub, invoice = _failed_invoice(db_session)

    class ExplodingGateway:
        def __init__(self):
            self.calls = 0

        def charge(self, request):
            self.calls += 1
            raise RuntimeError("totally unexpected boom")

    gateway = ExplodingGateway()
    summary = services.dispatch_due_retries(
        db_session, gateway, now=START + timedelta(days=1)
    )
    assert summary["errors"] == 1 and summary["failed"] == 1
    latest = services._latest_attempt(db_session, invoice.id)
    # Claim released (not wedged pending), error recorded, backoff set.
    assert latest.status == PaymentAttemptStatus.FAILED
    assert "RuntimeError" in latest.failure_reason
    assert "boom" in latest.failure_reason
    assert latest.next_retry_at == START + timedelta(days=1 + 3)
    assert latest.idempotency_key
    db_session.expire_all()
    assert db_session.get(Invoice, invoice.id).status in ("open", "overdue")

    # Next due retry runs normally and succeeds.
    ok = SimulatedGateway(True)
    summary = services.dispatch_due_retries(
        db_session, ok, now=START + timedelta(days=4)
    )
    assert summary["succeeded"] == 1
    assert db_session.get(Invoice, invoice.id).status == "paid"


def test_ambiguous_charge_never_debits_twice(db_session):
    _c, _sub, invoice = _failed_invoice(db_session)
    # Call 1: gateway charges, response is lost -> unknown outcome.
    gateway = SimulatedGateway(True, ambiguous_on={1})
    summary = services.dispatch_due_retries(
        db_session, gateway, now=START + timedelta(days=1)
    )
    assert summary["errors"] == 1 and summary["failed"] == 1
    assert len(gateway.charges) == 1  # money already moved
    first_key = gateway.requests[0].idempotency_key
    assert first_key

    # Retry after backoff reuses the same idempotency key: gateway
    # returns the original result, no second debit, invoice settles.
    summary = services.dispatch_due_retries(
        db_session, gateway, now=START + timedelta(days=4)
    )
    assert summary["succeeded"] == 1
    assert len(gateway.requests) == 2
    assert gateway.requests[1].idempotency_key == first_key
    assert len(gateway.charges) == 1
    db_session.expire_all()
    assert db_session.get(Invoice, invoice.id).status == "paid"


def test_crash_between_claim_and_result_reclaims_same_key(db_session):
    _c, _sub, invoice = _failed_invoice(db_session)
    gateway = SimulatedGateway(True)
    # Dispatcher claimed, charged the gateway, crashed before
    # recording the result: pending claim + charge already in ledger.
    key = "crash-key-123"
    gateway.charge(
        ChargeRequest(
            invoice_id=invoice.id,
            customer_id=invoice.customer_id,
            subscription_id=invoice.subscription_id,
            amount_cents=invoice.total_cents,
            idempotency_key=key,
        )
    )
    db_session.add(
        PaymentAttempt(
            invoice_id=invoice.id,
            amount_cents=invoice.total_cents,
            status=PaymentAttemptStatus.PENDING,
            attempted_at=START + timedelta(days=1),
            claimed_at=START + timedelta(days=1),
            claim_token="dead-dispatcher",
            idempotency_key=key,
        )
    )
    db_session.commit()
    assert len(gateway.charges) == 1

    summary = services.dispatch_due_retries(
        db_session, gateway, now=START + timedelta(days=1, hours=1)
    )
    assert summary["reclaimed"] == 1 and summary["succeeded"] == 1
    assert gateway.requests[-1].idempotency_key == key
    assert len(gateway.charges) == 1  # still exactly one debit
    db_session.expire_all()
    assert db_session.get(Invoice, invoice.id).status == "paid"


def test_definite_decline_gets_fresh_idempotency_key(db_session):
    _c, _sub, invoice = _failed_invoice(db_session)
    gateway = SimulatedGateway([False, True])
    services.dispatch_due_retries(
        db_session, gateway, now=START + timedelta(days=1)
    )
    services.dispatch_due_retries(
        db_session, gateway, now=START + timedelta(days=4)
    )
    keys = [r.idempotency_key for r in gateway.requests]
    assert keys[0] and keys[1] and keys[0] != keys[1]
    assert len(gateway.charges) == 1


# ------------------------------------------------ credit-covered settlement


def test_exact_credit_settles_without_gateway_or_dunning(db_session):
    customer, _plan, sub = _setup(db_session, credit=3000)
    invoice = services.generate_invoice(db_session, sub, START)
    db_session.expire_all()
    invoice = db_session.get(Invoice, invoice.id)
    assert invoice.total_cents == 0
    assert invoice.credit_applied_cents == 3000
    assert invoice.status == "paid"
    assert invoice.paid_at is not None
    assert db_session.get(Customer, customer.id).credit_balance_cents == 0
    attempts = db_session.scalars(
        select(PaymentAttempt).where(PaymentAttempt.invoice_id == invoice.id)
    ).all()
    assert len(attempts) == 1
    assert attempts[0].status == PaymentAttemptStatus.SUCCEEDED
    assert attempts[0].amount_cents == 0
    assert attempts[0].gateway_ref == "credit_balance"
    # Never enters dunning, never goes overdue.
    gateway = SimulatedGateway(True)
    summary = services.dispatch_due_retries(
        db_session, gateway, now=START + timedelta(days=30)
    )
    assert summary["claimed"] == 0 and gateway.requests == []
    services.run_billing_cycle(
        db_session, db_session.get(Customer, customer.id),
        now=START + timedelta(days=10),
    )
    assert db_session.get(Invoice, invoice.id).status == "paid"


def test_credit_above_invoice_keeps_remainder(db_session):
    customer, _plan, sub = _setup(db_session, credit=5000)
    invoice = services.generate_invoice(db_session, sub, START)
    assert invoice.status == "paid" and invoice.total_cents == 0
    db_session.expire_all()
    assert db_session.get(Customer, customer.id).credit_balance_cents == 2000


def test_partial_credit_charges_only_remainder(db_session):
    customer, _plan, sub = _setup(db_session, credit=1000)
    invoice = services.generate_invoice(db_session, sub, START)
    assert invoice.status == "open"
    assert invoice.credit_applied_cents == 1000
    assert invoice.total_cents == 2000
    db_session.expire_all()
    assert db_session.get(Customer, customer.id).credit_balance_cents == 0
    services.record_payment_attempt(
        db_session, invoice, success=False, gateway_ref="gw",
        attempted_at=START,
    )
    gateway = SimulatedGateway(True)
    summary = services.dispatch_due_retries(
        db_session, gateway, now=START + timedelta(days=1)
    )
    assert summary["succeeded"] == 1
    assert gateway.requests[0].amount_cents == 2000


def test_trial_first_invoice_covered_by_credit_activates(db_session):
    customer, _plan, sub = _setup(db_session, credit=3000, trial_days=14)
    services.run_billing_cycle(
        db_session, customer, now=START + timedelta(days=14)
    )
    db_session.expire_all()
    sub = db_session.get(Subscription, sub.id)
    invoice = db_session.scalar(
        select(Invoice).where(Invoice.subscription_id == sub.id)
    )
    assert invoice.status == "paid" and invoice.total_cents == 0
    assert sub.status == "active" and sub.trial_end is None


def test_legacy_zero_invoice_settles_in_billing_cycle(db_session):
    customer, _plan, sub = _setup(db_session, credit=3000)
    invoice = services.generate_invoice(db_session, sub, START)
    # Simulate a pre-settlement-era row: zero total but still open.
    invoice.status = "open"
    invoice.paid_at = None
    db_session.commit()
    services.run_billing_cycle(
        db_session, customer, now=START + timedelta(days=5)
    )
    db_session.expire_all()
    assert db_session.get(Invoice, invoice.id).status == "paid"


# ------------------------------------------------------------ dunning worker


def test_worker_loop_cycles_and_survives_cycle_error():
    calls = []

    def flaky():
        calls.append(1)
        if len(calls) == 2:
            raise RuntimeError("cycle boom")
        return {"claimed": 0}

    cycles = run_worker(
        interval_seconds=0.01, max_cycles=4, cycle_fn=flaky,
        stop_event=threading.Event(),
    )
    assert cycles == 4 and len(calls) == 4


def test_worker_stops_on_event_and_validates_interval():
    stop = threading.Event()
    stop.set()
    assert run_worker(
        interval_seconds=0.01, cycle_fn=lambda: {}, stop_event=stop
    ) == 0
    try:
        run_worker(interval_seconds=0, cycle_fn=lambda: {})
        raise AssertionError("expected ValueError")
    except ValueError:
        pass


def test_worker_run_once_dispatches_due_retry(db_session):
    _c, _sub, invoice = _failed_invoice(db_session)
    gateway = SimulatedGateway(True)
    summary = run_once(
        lambda: db_session, gateway, now=START + timedelta(days=1)
    )
    assert summary["succeeded"] == 1
    db_session.expire_all()
    assert db_session.get(Invoice, invoice.id).status == "paid"
    paid = db_session.scalar(
        select(func.count(PaymentAttempt.id)).where(
            PaymentAttempt.invoice_id == invoice.id,
            PaymentAttempt.status == PaymentAttemptStatus.SUCCEEDED,
        )
    )
    assert paid == 1
