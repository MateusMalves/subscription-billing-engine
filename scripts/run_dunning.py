"""Run the dunning dispatcher for all customers (cron/worker entrypoint).

Usage: python -m scripts.run_dunning
SIMULATED_GATEWAY_SUCCESS=false scripts a failing gateway; the
default simulated outcome is success. No real gateway is called.
"""

from __future__ import annotations

import os

from app import services
from app.db import SessionLocal
from app.gateway import SimulatedGateway


def main() -> None:
    success = os.getenv("SIMULATED_GATEWAY_SUCCESS", "true").lower() != "false"
    db = SessionLocal()
    try:
        summary = services.dispatch_due_retries(db, SimulatedGateway(success))
        print(summary)
    finally:
        db.close()


if __name__ == "__main__":
    main()
