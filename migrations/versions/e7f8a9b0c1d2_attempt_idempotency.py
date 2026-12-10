"""payment attempt idempotency key and failure reason

Revision ID: e7f8a9b0c1d2
Revises: d5e6f7a8b9c0
Create Date: 2026-12-10

- ``payment_attempts.idempotency_key``: stable key persisted with the
  dispatcher claim, before the gateway call, and reused on stale
  reclaim / retry after an unknown-outcome error so an ambiguous
  charge is never debited twice. Indexed, not unique: a retry after
  an unknown outcome is a new attempt row carrying the same key.
- ``payment_attempts.failure_reason``: exception recorded when the
  gateway call itself blew up (null for plain declines).
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "e7f8a9b0c1d2"
down_revision: str | None = "d5e6f7a8b9c0"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "payment_attempts",
        sa.Column("idempotency_key", sa.String(64), nullable=True),
    )
    op.create_index(
        "ix_payment_attempts_idempotency_key",
        "payment_attempts",
        ["idempotency_key"],
    )
    op.add_column(
        "payment_attempts",
        sa.Column("failure_reason", sa.String(300), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("payment_attempts", "failure_reason")
    op.drop_index(
        "ix_payment_attempts_idempotency_key", table_name="payment_attempts"
    )
    op.drop_column("payment_attempts", "idempotency_key")
