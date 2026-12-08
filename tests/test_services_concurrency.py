"""Invoice generation idempotency at the service layer.

The (subscription_id, period_start) unique constraint plus the
IntegrityError fallback in generate_invoice is the guard against
duplicate invoices when two billing workers race the same period.
SQLite + StaticPool serializes writes, so this test pins the
sequential contract; the constraint itself is asserted directly.
"""

from __future__ import annotations

from datetime import UTC, datetime

from sqlalchemy import inspect

from app import services
from app.models import Subscription

UTC = UTC
START = datetime(2026, 1, 1, tzinfo=UTC)


def test_unique_constraint_on_subscription_period(db_session):
    uniques = {
        tuple(c["column_names"])
        for c in inspect(db_session.bind).get_unique_constraints("invoices")
    }
    assert ("subscription_id", "period_start") in uniques


def test_generate_invoice_twice_same_period(db_session):
    customer, _key = services.create_customer(db_session, "a@example.com", "A")
    plan = services.create_plan(db_session, "basic", "Basic", 3000, 1, 0)
    sub = services.create_subscription(db_session, customer, plan, START, 0)
    first = services.generate_invoice(db_session, sub, START)
    second = services.generate_invoice(db_session, sub, START)
    assert first.id == second.id
    assert isinstance(sub, Subscription)
