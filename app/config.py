from __future__ import annotations

import os


class Settings:
    def __init__(self) -> None:
        self.database_url: str = os.getenv(
            "DATABASE_URL", "sqlite:///./subscription_billing.db"
        )
        self.grace_period_days: int = int(os.getenv("GRACE_PERIOD_DAYS", "14"))
        self.dunning_worker_interval_seconds: float = float(
            os.getenv("DUNNING_WORKER_INTERVAL_SECONDS", "60")
        )
        if self.dunning_worker_interval_seconds <= 0:
            raise ValueError(
                "DUNNING_WORKER_INTERVAL_SECONDS must be > 0"
            )


settings = Settings()
