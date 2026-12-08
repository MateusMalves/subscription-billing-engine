from __future__ import annotations

import os


class Settings:
    def __init__(self) -> None:
        self.database_url: str = os.getenv(
            "DATABASE_URL", "sqlite:///./subscription_billing.db"
        )
        self.grace_period_days: int = int(os.getenv("GRACE_PERIOD_DAYS", "14"))


settings = Settings()
