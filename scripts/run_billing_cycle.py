"""Run the billing cycle for every customer (CLI entrypoint for cron/worker).

Usage: python -m scripts.run_billing_cycle [customer_email]
Without an email, runs for all customers.
"""

from __future__ import annotations

import sys

from sqlalchemy import select

from app import services
from app.db import SessionLocal
from app.models import Customer


def main() -> None:
    db = SessionLocal()
    try:
        query = select(Customer)
        if len(sys.argv) > 1:
            query = query.where(Customer.email == sys.argv[1])
        for customer in db.scalars(query).all():
            summary = services.run_billing_cycle(db, customer)
            print(customer.email, summary)
    finally:
        db.close()


if __name__ == "__main__":
    main()
