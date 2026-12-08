from __future__ import annotations

from fastapi import FastAPI

from app.api import router


def create_app() -> FastAPI:
    app = FastAPI(
        title="Subscription Billing Engine",
        description=(
            "Plans, subscriptions, proration, invoices and dunning. "
            "Payments are simulated; no real gateway is called."
        ),
        version="0.1.0",
    )
    app.include_router(router)
    return app


app = create_app()
