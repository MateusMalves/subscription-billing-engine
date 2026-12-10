"""concurrency guards, subscription origin, dunning claim

Revision ID: d5e6f7a8b9c0
Revises: c4f1a2b3d5e6
Create Date: 2026-12-10

- Partial unique index: one non-canceled subscription per customer,
  enforced by the database on PostgreSQL and SQLite alike.
- Optimistic-locking ``version`` on customers and subscriptions.
- ``subscriptions.started_at``: origin for period validation.
  Backfill: earliest invoice period_start, else current_period_start
  (same approximation as the billing-anchor backfill).
- Partial unique index: one pending payment attempt per invoice
  (the dunning dispatcher's claim), plus claim bookkeeping columns.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "d5e6f7a8b9c0"
down_revision: str | None = "c4f1a2b3d5e6"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "customers",
        sa.Column("version", sa.Integer(), nullable=False, server_default="1"),
    )
    op.add_column(
        "subscriptions",
        sa.Column("version", sa.Integer(), nullable=False, server_default="1"),
    )
    op.add_column(
        "subscriptions",
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.execute(
        "UPDATE subscriptions SET started_at = COALESCE("
        "(SELECT MIN(i.period_start) FROM invoices i "
        "WHERE i.subscription_id = subscriptions.id), "
        "subscriptions.current_period_start)"
    )
    with op.batch_alter_table("subscriptions") as batch_op:
        batch_op.alter_column(
            "started_at",
            existing_type=sa.DateTime(timezone=True),
            nullable=False,
        )
    op.create_index(
        "uq_subscriptions_one_non_canceled_per_customer",
        "subscriptions",
        ["customer_id"],
        unique=True,
        sqlite_where=sa.text("status != 'canceled'"),
        postgresql_where=sa.text("status != 'canceled'"),
    )
    op.add_column(
        "payment_attempts",
        sa.Column("claimed_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "payment_attempts",
        sa.Column("claim_token", sa.String(36), nullable=True),
    )
    op.create_index(
        "uq_payment_attempts_one_pending_per_invoice",
        "payment_attempts",
        ["invoice_id"],
        unique=True,
        sqlite_where=sa.text("status = 'pending'"),
        postgresql_where=sa.text("status = 'pending'"),
    )


def downgrade() -> None:
    op.drop_index(
        "uq_payment_attempts_one_pending_per_invoice", table_name="payment_attempts"
    )
    op.drop_column("payment_attempts", "claim_token")
    op.drop_column("payment_attempts", "claimed_at")
    op.drop_index(
        "uq_subscriptions_one_non_canceled_per_customer",
        table_name="subscriptions",
    )
    op.drop_column("subscriptions", "started_at")
    op.drop_column("subscriptions", "version")
    op.drop_column("customers", "version")
