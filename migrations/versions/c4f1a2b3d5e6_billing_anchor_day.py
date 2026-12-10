"""add subscription billing anchor day

Revision ID: c4f1a2b3d5e6
Revises: b202de4026d0
Create Date: 2026-12-10

Persists the original day of month each subscription started on so
period advances can be computed from that anchor instead of from the
previous (possibly month-end-clamped) period end, which drifted the
billing day (31 Jan -> 28 Feb -> 28 Mar ...).

Backfill: day of the earliest invoice period_start for the
subscription when one exists (that is the first billed period),
otherwise day of current_period_start. A subscription that already
drifted before this migration and has no invoice from its first
period cannot recover its original anchor; it keeps the day it
currently bills on.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "c4f1a2b3d5e6"
down_revision: str | None = "b202de4026d0"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "subscriptions",
        sa.Column("billing_anchor_day", sa.Integer(), nullable=True),
    )
    bind = op.get_bind()
    earliest_invoice = (
        "(SELECT MIN(i.period_start) FROM invoices i "
        "WHERE i.subscription_id = subscriptions.id)"
    )
    if bind.dialect.name == "postgresql":
        day_expr = (
            "CAST(EXTRACT(DAY FROM COALESCE("
            f"{earliest_invoice}, subscriptions.current_period_start)"
            ") AS INTEGER)"
        )
    else:  # SQLite stores datetimes as ISO strings
        day_expr = (
            "CAST(strftime('%d', COALESCE("
            f"{earliest_invoice}, subscriptions.current_period_start)"
            ") AS INTEGER)"
        )
    op.execute(f"UPDATE subscriptions SET billing_anchor_day = {day_expr}")
    with op.batch_alter_table("subscriptions") as batch_op:
        batch_op.alter_column(
            "billing_anchor_day", existing_type=sa.Integer(), nullable=False
        )
        batch_op.create_check_constraint(
            "ck_subscriptions_billing_anchor_day",
            "billing_anchor_day BETWEEN 1 AND 31",
        )


def downgrade() -> None:
    with op.batch_alter_table("subscriptions") as batch_op:
        batch_op.drop_constraint(
            "ck_subscriptions_billing_anchor_day", type_="check"
        )
        batch_op.drop_column("billing_anchor_day")
