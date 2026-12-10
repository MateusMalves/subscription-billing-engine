"""Dunning dispatcher execution (item 4): claim, due-only, exhaustion,
gateway failure recovery and stale-claim reclaim."""

from __future__ import annotations

import threading
import time
from datetime import UTC, datetime, timedelta

from sqlalchemy import create_engine, event, func, select
from sqlalchemy.orm import sessionmaker

from app import services
from app.db import Base
from app.gateway import SimulatedGateway
from app.models import (
    Customer,
    Invoice,
    PaymentAttempt,
    PaymentAttemptStatus,
    Plan,
    Subscription,
)

START = datetime(2026, 1, 1, tzinfo=UTC)


def _setup(db_session, fail_at=START):
    customer, _ = services.create_customer(db_session, "d@example.com", "D")
    plan = services.create_plan(db_session, "basic", "Basic", 3000, 1, 0)
    sub = services.create_subscription(db_session, customer, plan, START, 0)
    invoice = services.generate_invoice(db_session, sub, START)
    services.record_payment_attempt(
        db_session, invoice, success=False, gateway_ref="gw0",
        attempted_at=fail_at,
    )
    return customer, sub, invoice


def test_dispatcher_does_not_retry_before_due(db_session):
    _customer, _sub, invoice = _setup(db_session)
    gateway = SimulatedGateway(True)
    # First retry is due START + 1 day; one hour early must not charge.
    summary = services.dispatch_due_retries(
        db_session, gateway, now=START + timedelta(hours=23)
    )
    assert summary["claimed"] == 0
    assert gateway.requests == []
    attempts = db_session.scalars(
        select(PaymentAttempt).where(PaymentAttempt.invoice_id == invoice.id)
    ).all()
    assert len(attempts) == 1


def test_dispatcher_retries_when_due_and_recovers(db_session):
    _customer, sub, invoice = _setup(db_session)
    gateway = SimulatedGateway(True)
    summary = services.dispatch_due_retries(
        db_session, gateway, now=START + timedelta(days=1)
    )
    assert summary["succeeded"] == 1
    assert len(gateway.requests) == 1
    db_session.expire_all()
    assert db_session.get(Invoice, invoice.id).status == "paid"
    assert db_session.get(Subscription, sub.id).status == "active"
    latest = services._latest_attempt(db_session, invoice.id)
    assert latest.status == PaymentAttemptStatus.SUCCEEDED
    assert latest.next_retry_at is None


def test_dispatcher_exhausts_schedule(db_session):
    _customer, _sub, invoice = _setup(db_session)
    gateway = SimulatedGateway(False)
    now = START
    # Failures: initial manual + dispatcher retries at +1,+3,+5,+7,+10
    # days after each failure; the 6th failure exhausts the schedule.
    for delay in (1, 3, 5, 7, 10):
        now = now + timedelta(days=delay)
        summary = services.dispatch_due_retries(db_session, gateway, now=now)
        assert summary["failed"] == 1, (delay, summary)
    latest = services._latest_attempt(db_session, invoice.id)
    assert latest.next_retry_at is None
    # Nothing left to dispatch, ever.
    summary = services.dispatch_due_retries(
        db_session, gateway, now=now + timedelta(days=365)
    )
    assert summary["claimed"] == 0
    assert len(gateway.requests) == 5


def test_gateway_exception_recorded_as_failure_not_wedged(db_session):
    _customer, _sub, invoice = _setup(db_session)
    gateway = SimulatedGateway(True, raise_on={1})
    summary = services.dispatch_due_retries(
        db_session, gateway, now=START + timedelta(days=1)
    )
    assert summary["errors"] == 1
    assert summary["failed"] == 1
    latest = services._latest_attempt(db_session, invoice.id)
    assert latest.status == PaymentAttemptStatus.FAILED
    assert latest.gateway_ref.startswith("error:")
    assert latest.next_retry_at == START + timedelta(days=1 + 3)
    # Next due retry proceeds normally after the failure.
    summary = services.dispatch_due_retries(
        db_session, gateway, now=START + timedelta(days=4)
    )
    assert summary["succeeded"] == 1


def test_stale_claim_is_reclaimed(db_session):
    _customer, _sub, invoice = _setup(db_session)
    # Simulate a dispatcher that claimed and crashed an hour ago.
    db_session.add(
        PaymentAttempt(
            invoice_id=invoice.id,
            amount_cents=invoice.total_cents,
            status=PaymentAttemptStatus.PENDING,
            attempted_at=START + timedelta(days=1),
            claimed_at=START + timedelta(days=1),
            claim_token="crashed-token",
        )
    )
    db_session.commit()
    gateway = SimulatedGateway(True)
    # Fresh claim (within TTL) is respected...
    summary = services.dispatch_due_retries(
        db_session, gateway, now=START + timedelta(days=1, minutes=5)
    )
    assert summary["claimed"] == 0
    # ...but after the TTL it is reclaimed and executed once.
    summary = services.dispatch_due_retries(
        db_session, gateway, now=START + timedelta(days=1, hours=1)
    )
    assert summary["reclaimed"] == 1
    assert summary["succeeded"] == 1
    assert len(gateway.requests) == 1


def test_concurrent_dispatchers_charge_once(tmp_path):
    engine = create_engine(
        f"sqlite:///{tmp_path}/dunning.db",
        connect_args={"check_same_thread": False, "timeout": 30},
    )

    @event.listens_for(engine, "connect")
    def _wal(dbapi_conn, _record):
        dbapi_conn.execute("PRAGMA journal_mode=WAL")
        dbapi_conn.execute("PRAGMA busy_timeout=30000")

    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    db = factory()
    _customer, _sub, invoice = _setup(db)
    invoice_id = invoice.id
    db.close()

    class SlowGateway(SimulatedGateway):
        def charge(self, request):
            time.sleep(0.3)
            return super().charge(request)

    gateway = SlowGateway(True)
    barrier = threading.Barrier(2)
    summaries = []

    def dispatch():
        session = factory()
        try:
            barrier.wait(timeout=10)
            summaries.append(
                services.dispatch_due_retries(
                    session, gateway, now=START + timedelta(days=1)
                )
            )
        finally:
            session.close()

    threads = [threading.Thread(target=dispatch) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)

    assert len(gateway.requests) == 1
    assert sum(s["succeeded"] for s in summaries) == 1
    db = factory()
    succeeded = db.scalar(
        select(func.count(PaymentAttempt.id)).where(
            PaymentAttempt.invoice_id == invoice_id,
            PaymentAttempt.status == PaymentAttemptStatus.SUCCEEDED,
        )
    )
    assert succeeded == 1
    assert db.get(Invoice, invoice_id).status == "paid"
    # Customer/Plan imports are used by _setup through services; keep
    # references so linters see the intent of this module.
    assert Customer is not None and Plan is not None
    db.close()
