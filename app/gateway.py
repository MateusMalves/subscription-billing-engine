"""Simulated payment gateway for the dunning dispatcher.

No real gateway is called. ``SimulatedGateway`` plays back scripted
outcomes (or a callable) so retry execution, exhaustion and failure
recovery are demonstrable and testable end to end.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Protocol


@dataclass(frozen=True)
class ChargeRequest:
    invoice_id: str
    customer_id: str
    subscription_id: str
    amount_cents: int


@dataclass(frozen=True)
class ChargeResult:
    success: bool
    gateway_ref: str


class GatewayError(Exception):
    """The gateway call itself failed (timeout, 5xx, ...)."""


class PaymentGateway(Protocol):
    def charge(self, request: ChargeRequest) -> ChargeResult: ...


class SimulatedGateway:
    """Scripted gateway: bool, iterable of bools, or callable.

    Every request is recorded in ``requests`` so tests can assert the
    dispatcher charged exactly once. ``raise_on`` makes the Nth call
    (1-based) raise ``GatewayError`` to exercise failure recovery.
    """

    def __init__(
        self,
        outcomes: bool
        | Iterable[bool]
        | Callable[[ChargeRequest], bool] = True,
        *,
        raise_on: set[int] | None = None,
    ) -> None:
        self._outcomes = outcomes
        self._queue: list[bool] | None = (
            list(outcomes)
            if isinstance(outcomes, Iterable) and not isinstance(outcomes, bool)
            else None
        )
        self._raise_on = raise_on or set()
        self.requests: list[ChargeRequest] = []

    def charge(self, request: ChargeRequest) -> ChargeResult:
        self.requests.append(request)
        call = len(self.requests)
        if call in self._raise_on:
            raise GatewayError(f"simulated gateway failure on call {call}")
        if callable(self._outcomes):
            success = bool(self._outcomes(request))
        elif self._queue is not None:
            success = self._queue.pop(0) if self._queue else True
        else:
            success = bool(self._outcomes)
        return ChargeResult(
            success=success,
            gateway_ref=f"sim_{'ok' if success else 'fail'}_{call}",
        )
