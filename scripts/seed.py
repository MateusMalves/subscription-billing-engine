"""Seed one customer, two plans and a subscription. Prints the API key once."""

from __future__ import annotations

from datetime import UTC, datetime

from app import services
from app.db import SessionLocal


def main() -> None:
    db = SessionLocal()
    try:
        customer, api_key = services.create_customer(db, "demo@example.com", "Demo")
        print(f"customer_id={customer.id}")
        print(f"api_key={api_key}  # store this; only its hash is kept")
        basic = services.create_plan(db, "basic", "Basic", 3000, 1, 0)
        pro = services.create_plan(db, "pro", "Pro", 9000, 1, 1000)
        sub = services.create_subscription(
            db, customer, basic, datetime.now(UTC), trial_days=0
        )
        print(f"basic_plan={basic.id} pro_plan={pro.id} subscription={sub.id}")
    finally:
        db.close()


if __name__ == "__main__":
    main()
