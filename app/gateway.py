"""Simulated payment gateway for the dunning dispatcher.

No real gateway is called. ``SimulatedGateway`` plays back scripted
outcomes (or a callable) so retry execution, exhaustion and failure
recovery are demonstrable and testable end to end.

Idempotency contract: every ``ChargeRequest`` carries an
``idempotency_key`` identifying one logical charge. A gateway must
honor it: repeating a charge with a key it already processed returns
the original result without debiting again. That is what makes an
ambiguous failure (the gateway charged, but the response was lost)
safe to retry. ``SimulatedGateway`` implements the contract with an
in-memory ledger keyed by idempotency key; ``charges`` records the
actual debits, ``requests`` every call received.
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
    idempotency_key: str = ""


@dataclass(frozen=True)
class ChargeResult:
    success: bool
    gateway_ref: str


class GatewayError(Exception):
    """The gateway call itself failed (timeout, 5xx, ...).

    The outcome is unknown to the caller: the charge may or may not
    have happened. Retrying is only safe with the same idempotency
    key.
    """


class PaymentGateway(Protocol):
    def charge(self, request: ChargeRequest) -> ChargeResult: ...


class SimulatedGateway:
    """Scripted gateway: bool, iterable of bools, or callable.

    ``raise_on`` makes the Nth call (1-based) raise ``GatewayError``
    before charging (definite failure). ``ambiguous_on`` makes the
    Nth call record the charge and *then* raise ``GatewayError``,
    simulating a lost response: the money moved, the caller does not
    know. A later call with the same idempotency key returns the
    recorded result and does not charge again.
    """

    def __init__(
        self,
        outcomes: bool
        | Iterable[bool]
        | Callable[[ChargeRequest], bool] = True,
        *,
        raise_on: set[int] | None = None,
        ambiguous_on: set[int] | None = None,
    ) -> None:
        self._outcomes = outcomes
        self._queue: list[bool] | None = (
            list(outcomes)
            if isinstance(outcomes, Iterable) and not isinstance(outcomes, bool)
            else None
        )
        self._raise_on = raise_on or set()
        self._ambiguous_on = ambiguous_on or set()
        self.requests: list[ChargeRequest] = []
        self.charges: list[ChargeRequest] = []
        self._ledger: dict[str, ChargeResult] = {}

    def charge(self, request: ChargeRequest) -> ChargeResult:
        self.requests.append(request)
        key = request.idempotency_key
        if key and key in self._ledger:
            # Idempotent replay: original outcome, no second debit.
            return self._ledger[key]
        call = len(self.requests)
        if call in self._raise_on:
            raise GatewayError(f"simulated gateway failure on call {call}")
        if callable(self._outcomes):
            success = bool(self._outcomes(request))
        elif self._queue is not None:
            success = self._queue.pop(0) if self._queue else True
        else:
            success = bool(self._outcomes)
        result = ChargeResult(
            success=success,
            gateway_ref=f"sim_{'ok' if success else 'fail'}_{call}",
        )
        if key:
            self._ledger[key] = result
        if success:
            self.charges.append(request)
        if call in self._ambiguous_on:
            raise GatewayError(
                f"simulated lost response after charge on call {call}"
            )
        return result
