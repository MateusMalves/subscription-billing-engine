"""Autonomous dunning worker: periodic dispatcher, no external cron.

Run it as its own process::

    python -m app.dunning_worker

Every ``DUNNING_WORKER_INTERVAL_SECONDS`` (default 60) it opens a
fresh session and runs one ``dispatch_due_retries`` cycle through the
simulated gateway (``SIMULATED_GATEWAY_SUCCESS=false`` scripts
declines; no real gateway is ever called, zero cost).

Safety properties:

- Multiple workers may run at once: the dispatcher's atomic claim
  (one pending attempt per invoice, enforced by a partial unique
  index) guarantees a due retry is charged by exactly one of them.
- A cycle that blows up is logged and the worker keeps looping; one
  bad cycle never kills the process.
- SIGTERM/SIGINT set a stop flag: the current cycle finishes, then
  the worker exits (graceful shutdown, no half-finalized claim from
  the signal itself; a hard kill still leaves only a claim that
  expires via TTL and is reclaimed with the same idempotency key).
- Logs are structured JSON lines on stdout.
"""

from __future__ import annotations

import json
import logging
import os
import signal
import threading
from collections.abc import Callable
from datetime import UTC, datetime

from sqlalchemy.orm import Session, sessionmaker

from app import services
from app.config import settings
from app.db import SessionLocal
from app.gateway import PaymentGateway, SimulatedGateway

logger = logging.getLogger("dunning_worker")


def _log(event: str, **fields: object) -> None:
    logger.info(
        json.dumps(
            {
                "ts": datetime.now(UTC).isoformat(),
                "event": event,
                **fields,
            },
            default=str,
        )
    )


def run_once(
    session_factory: sessionmaker[Session],
    gateway: PaymentGateway,
    now: datetime | None = None,
) -> dict[str, int]:
    """One dispatcher cycle on a fresh session."""
    db = session_factory()
    try:
        return services.dispatch_due_retries(db, gateway, now=now)
    finally:
        db.close()


def run_worker(
    *,
    interval_seconds: float | None = None,
    session_factory: sessionmaker[Session] = SessionLocal,
    gateway: PaymentGateway | None = None,
    stop_event: threading.Event | None = None,
    max_cycles: int | None = None,
    cycle_fn: Callable[[], dict[str, int]] | None = None,
) -> int:
    """Loop dispatch cycles until stopped. Returns cycles completed.

    ``cycle_fn``/``max_cycles`` exist for tests; production uses the
    real dispatcher and runs until SIGTERM/SIGINT.
    """
    interval = (
        settings.dunning_worker_interval_seconds
        if interval_seconds is None
        else interval_seconds
    )
    if interval <= 0:
        raise ValueError("dunning worker interval must be > 0 seconds")
    stop = stop_event if stop_event is not None else threading.Event()
    if gateway is None:
        success = (
            os.getenv("SIMULATED_GATEWAY_SUCCESS", "true").lower() != "false"
        )
        gateway = SimulatedGateway(success)
    if cycle_fn is None:

        def cycle_fn() -> dict[str, int]:
            return run_once(session_factory, gateway)  # type: ignore[arg-type]

    _log("dunning_worker_started", interval_seconds=interval)
    cycles = 0
    while not stop.is_set():
        try:
            summary = cycle_fn()
            _log("dunning_cycle", cycle=cycles + 1, **summary)
        except Exception as exc:  # noqa: BLE001 - worker must survive
            _log(
                "dunning_cycle_error",
                cycle=cycles + 1,
                error=f"{type(exc).__name__}: {exc}",
            )
        cycles += 1
        if max_cycles is not None and cycles >= max_cycles:
            break
        # Interruptible sleep: SIGTERM wakes us immediately instead
        # of waiting out the interval.
        stop.wait(interval)
    _log("dunning_worker_stopped", cycles=cycles)
    return cycles


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    stop = threading.Event()

    def _handle(signum: int, _frame: object) -> None:
        _log("dunning_worker_signal", signal=signum)
        stop.set()

    signal.signal(signal.SIGTERM, _handle)
    signal.signal(signal.SIGINT, _handle)
    run_worker(stop_event=stop)


if __name__ == "__main__":
    main()
