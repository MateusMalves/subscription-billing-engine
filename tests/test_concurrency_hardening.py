"""Concurrency hardening (items 2 and 3) against a real file database.

Unlike the StaticPool fixtures, these tests use a file-backed SQLite
database with independent sessions per thread, so the races are real:
partial unique index, optimistic-locking versions and credit-balance
retry all have to hold in the database, not in application code.
PostgreSQL variants are gated on TEST_DATABASE_URL (or a PostgreSQL
DATABASE_URL, as in CI) and marked ``postgres``.
"""

from __future__ import annotations

import os
import threading
from datetime import UTC, datetime

import pytest
from sqlalchemy import create_engine, event, func, select
from sqlalchemy.orm import sessionmaker

from app import services
from app.db import Base
from app.models import Customer, Invoice, Plan, Subscription, SubscriptionStatus

START = datetime(2026, 1, 1, tzinfo=UTC)
CHANGE_AT = datetime(2026, 1, 16, 12, tzinfo=UTC)


def _file_factory(tmp_path):
    engine = create_engine(
        f"sqlite:///{tmp_path}/race.db",
        connect_args={"check_same_thread": False, "timeout": 30},
    )

    @event.listens_for(engine, "connect")
    def _wal(dbapi_conn, _record):
        dbapi_conn.execute("PRAGMA journal_mode=WAL")
        dbapi_conn.execute("PRAGMA busy_timeout=30000")

    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


def _seed(factory, credit_cents=0):
    db = factory()
    customer, _ = services.create_customer(db, "race@example.com", "Race")
    basic = services.create_plan(db, "basic", "Basic", 3000, 1, 0)
    pro = services.create_plan(db, "pro", "Pro", 9000, 1, 0)
    if credit_cents:
        customer.credit_balance_cents = credit_cents
        db.commit()
    ids = (customer.id, basic.id, pro.id)
    db.close()
    return ids


def _run_threads(workers):
    barrier = threading.Barrier(len(workers))
    results: list = [None] * len(workers)

    def run(index, fn):
        barrier.wait(timeout=10)
        try:
            results[index] = ("ok", fn())
        except Exception as exc:  # noqa: BLE001 - asserted by caller
            results[index] = ("error", exc)

    threads = [
        threading.Thread(target=run, args=(i, fn)) for i, fn in enumerate(workers)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    assert all(not t.is_alive() for t in threads)
    return results


# --------------------------------------------------------------- item 2


def test_concurrent_create_subscription_only_one_wins(tmp_path):
    factory = _file_factory(tmp_path)
    customer_id, basic_id, _pro_id = _seed(factory)

    def create():
        db = factory()
        try:
            customer = db.get(Customer, customer_id)
            plan = db.get(Plan, basic_id)
            return services.create_subscription(db, customer, plan, START, 0).id
        finally:
            db.close()

    results = _run_threads([create, create])
    outcomes = sorted(kind for kind, _ in results)
    assert outcomes == ["error", "ok"]
    error = next(value for kind, value in results if kind == "error")
    assert isinstance(error, services.DomainError)
    assert error.status_code == 409

    db = factory()
    count = db.scalar(select(func.count(Subscription.id)))
    assert count == 1
    db.close()


def test_partial_index_blocks_uncommitted_race(tmp_path):
    """Deterministic race: A inserts but has not committed when B runs
    its pre-check (which cannot see A's row). The database, not the
    pre-check, must reject B."""
    factory = _file_factory(tmp_path)
    customer_id, basic_id, _pro_id = _seed(factory)

    db_a = factory()
    customer_a = db_a.get(Customer, customer_id)
    plan_a = db_a.get(Plan, basic_id)
    db_a.add(
        Subscription(
            customer_id=customer_id,
            plan_id=basic_id,
            status=SubscriptionStatus.ACTIVE,
            billing_anchor_day=1,
            started_at=START,
            current_period_start=START,
            current_period_end=datetime(2026, 2, 1, tzinfo=UTC),
            created_at=START,
        )
    )
    db_a.flush()  # row exists in A's transaction, invisible to B

    outcome = {}

    def create_b():
        db_b = factory()
        try:
            customer = db_b.get(Customer, customer_id)
            plan = db_b.get(Plan, basic_id)
            outcome["result"] = services.create_subscription(
                db_b, customer, plan, START, 0
            )
        except Exception as exc:  # noqa: BLE001
            outcome["error"] = exc
        finally:
            db_b.close()

    thread = threading.Thread(target=create_b)
    thread.start()
    thread.join(timeout=2)
    db_a.commit()  # now B's insert must hit the partial unique index
    thread.join(timeout=30)
    assert not thread.is_alive()
    assert isinstance(outcome.get("error"), services.DomainError)
    assert outcome["error"].status_code == 409
    assert customer_a is not None and plan_a is not None
    db_a.close()


def test_resubscribe_after_cancel_and_multiple_canceled(tmp_path):
    factory = _file_factory(tmp_path)
    customer_id, basic_id, _pro_id = _seed(factory)
    db = factory()
    customer = db.get(Customer, customer_id)
    plan = db.get(Plan, basic_id)
    for _ in range(2):
        sub = services.create_subscription(db, customer, plan, START, 0)
        services.cancel_subscription(db, sub, at_period_end=False)
    third = services.create_subscription(db, customer, plan, START, 0)
    assert third.status == SubscriptionStatus.ACTIVE
    assert db.scalar(select(func.count(Subscription.id))) == 3
    db.close()


# --------------------------------------------------------------- item 3


def test_concurrent_change_plan_only_one_wins(tmp_path):
    factory = _file_factory(tmp_path)
    customer_id, basic_id, pro_id = _seed(factory)
    db = factory()
    sub = services.create_subscription(
        db, db.get(Customer, customer_id), db.get(Plan, basic_id), START, 0
    )
    sub_id = sub.id
    db.close()

    def change():
        session = factory()
        try:
            subscription = session.get(Subscription, sub_id)
            new_plan = session.get(Plan, pro_id)
            result, invoice = services.change_plan(
                session, subscription, new_plan, CHANGE_AT
            )
            return result.net_cents, invoice.id if invoice else None
        finally:
            session.close()

    results = _run_threads([change, change])
    assert sorted(kind for kind, _ in results) == ["error", "ok"]
    error = next(value for kind, value in results if kind == "error")
    assert isinstance(error, services.DomainError)
    assert error.status_code == 409

    db = factory()
    subscription = db.get(Subscription, sub_id)
    assert subscription.plan_id == pro_id
    # Exactly one adjustment invoice, no double charge.
    assert db.scalar(select(func.count(Invoice.id))) == 1
    db.close()


def test_concurrent_generate_different_periods_shared_credit(tmp_path):
    factory = _file_factory(tmp_path)
    # Credit covers one 3000 invoice fully, not two.
    customer_id, basic_id, _pro_id = _seed(factory, credit_cents=3000)
    db = factory()
    sub = services.create_subscription(
        db, db.get(Customer, customer_id), db.get(Plan, basic_id), START, 0
    )
    # Advance the current period so Jan and Feb are both valid starts.
    sub.current_period_start = datetime(2026, 2, 1, tzinfo=UTC)
    sub.current_period_end = datetime(2026, 3, 1, tzinfo=UTC)
    db.commit()
    sub_id = sub.id
    db.close()

    def generate(period_start):
        def work():
            session = factory()
            try:
                subscription = session.get(Subscription, sub_id)
                invoice = services.generate_invoice(
                    session, subscription, period_start
                )
                return invoice.credit_applied_cents, invoice.total_cents
            finally:
                session.close()

        return work

    results = _run_threads(
        [
            generate(datetime(2026, 1, 1, tzinfo=UTC)),
            generate(datetime(2026, 2, 1, tzinfo=UTC)),
        ]
    )
    assert [kind for kind, _ in results] == ["ok", "ok"], results
    credits = sorted(value[0] for _kind, value in results)
    assert credits == [0, 3000]  # credit applied once, never twice

    db = factory()
    customer = db.get(Customer, customer_id)
    assert customer.credit_balance_cents == 0
    assert db.scalar(select(func.count(Invoice.id))) == 2
    db.close()


def test_change_plan_atomic_rollback_on_commit_failure(tmp_path, monkeypatch):
    factory = _file_factory(tmp_path)
    customer_id, basic_id, pro_id = _seed(factory)
    db = factory()
    sub = services.create_subscription(
        db, db.get(Customer, customer_id), db.get(Plan, basic_id), START, 0
    )
    original_commit = db.commit
    calls = {"count": 0}

    def failing_commit():
        calls["count"] += 1
        raise RuntimeError("simulated commit failure")

    monkeypatch.setattr(db, "commit", failing_commit)
    with pytest.raises(RuntimeError):
        services.change_plan(db, sub, db.get(Plan, pro_id), CHANGE_AT)
    monkeypatch.setattr(db, "commit", original_commit)
    db.rollback()
    db.expire_all()
    # Nothing half-applied: plan unchanged, no adjustment invoice.
    assert db.get(Subscription, sub.id).plan_id == basic_id
    assert db.scalar(select(func.count(Invoice.id))) == 0
    db.close()


# ------------------------------------------------------------ PostgreSQL


def _postgres_url() -> str | None:
    url = os.getenv("TEST_DATABASE_URL") or os.getenv("DATABASE_URL", "")
    return url if url.startswith("postgresql") else None


@pytest.mark.postgres
@pytest.mark.skipif(
    _postgres_url() is None, reason="needs TEST_DATABASE_URL (PostgreSQL)"
)
def test_postgres_concurrent_create_and_change_plan():
    """Same races on PostgreSQL: partial index + FOR UPDATE + version.

    Runs in CI, where DATABASE_URL points at the PostgreSQL service
    and Alembic has already created the schema.
    """
    engine = create_engine(_postgres_url(), pool_size=5, max_overflow=5)
    Base.metadata.drop_all(engine)
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    try:
        customer_id, basic_id, pro_id = _seed(factory)

        def create():
            db = factory()
            try:
                return services.create_subscription(
                    db, db.get(Customer, customer_id), db.get(Plan, basic_id),
                    START, 0,
                ).id
            finally:
                db.close()

        results = _run_threads([create, create])
        assert sorted(kind for kind, _ in results) == ["error", "ok"]
        sub_id = next(value for kind, value in results if kind == "ok")

        def change():
            db = factory()
            try:
                result, _invoice = services.change_plan(
                    db,
                    db.get(Subscription, sub_id),
                    db.get(Plan, pro_id),
                    CHANGE_AT,
                )
                return result.net_cents
            finally:
                db.close()

        results = _run_threads([change, change])
        assert sorted(kind for kind, _ in results) == ["error", "ok"]
        db = factory()
        assert db.scalar(select(func.count(Invoice.id))) == 1
        db.close()
    finally:
        Base.metadata.drop_all(engine)
        engine.dispose()
