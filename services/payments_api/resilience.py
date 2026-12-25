"""Circuit breaker around the acquirer.

When the bank is down every call costs a full timeout (3 s x 2 attempts). Under load that piles
up requests and exhausts our workers on a dependency that cannot answer. The breaker watches the
last ``window`` calls; once that many have happened and at least ``failure_ratio`` of them
failed, it *opens*: calls fail immediately for ``open_seconds`` without touching the bank.
After that one probe call is let through (*half-open*); success closes the breaker, failure
re-opens it for another period.

Only ``AcquirerUnavailable`` counts as a failure. A decline is a working bank saying no.
State is per process: each API instance learns about a sick bank on its own, in 20 calls.
"""

from __future__ import annotations

import time
from collections import deque
from collections.abc import Awaitable, Callable
from typing import Literal, TypeVar

from libs.common.logging import get_logger
from services.payments_api.acquirer import (
    Acquirer,
    AcquirerRejected,
    AcquirerResult,
    AcquirerUnavailable,
)

log = get_logger("payments_api.breaker")
T = TypeVar("T")


class AcquirerCircuitOpen(AcquirerUnavailable):
    """Raised without calling the bank, because the breaker is open."""

    def __init__(self, retry_after_seconds: int) -> None:
        super().__init__(f"acquirer circuit open; retry in {retry_after_seconds}s")
        self.retry_after_seconds = retry_after_seconds


class CircuitBreaker:
    def __init__(
        self,
        *,
        window: int = 20,
        failure_ratio: float = 0.5,
        open_seconds: float = 30.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._window = window
        self._ratio = failure_ratio
        self._open_seconds = open_seconds
        self._clock = clock
        self._results: deque[bool] = deque(maxlen=window)  # True = failure
        self._opened_at: float | None = None
        self._probing = False

    @property
    def state(self) -> str:
        if self._opened_at is None:
            return "closed"
        return "half_open" if self._remaining() <= 0 else "open"

    def _remaining(self) -> float:
        assert self._opened_at is not None
        return self._open_seconds - (self._clock() - self._opened_at)

    def retry_after_seconds(self) -> int:
        """Whole seconds until the breaker will allow a probe (0 if it would allow one now)."""
        if self._opened_at is None:
            return 0
        return max(0, int(self._remaining() + 0.999))

    def _admit(self) -> bool:
        """May this call go to the bank? Returns True if it is the half-open probe."""
        if self._opened_at is None:
            return False
        if self._remaining() > 0 or self._probing:
            raise AcquirerCircuitOpen(max(1, self.retry_after_seconds()))
        self._probing = True
        return True

    def _record(self, failed: bool, probe: bool) -> None:
        if probe:
            self._probing = False
            if failed:
                self._opened_at = self._clock()
                log.warning("breaker_reopened")
            else:
                self._opened_at = None
                self._results.clear()
                log.info("breaker_closed")
            return
        if self._opened_at is not None:
            return  # a call that started before the breaker opened; ignore its late result
        self._results.append(failed)
        if len(self._results) == self._window and sum(self._results) / self._window >= self._ratio:
            self._opened_at = self._clock()
            log.warning(
                "breaker_opened",
                failures=sum(self._results),
                calls=self._window,
                open_seconds=self._open_seconds,
            )

    async def call(self, fn: Callable[..., Awaitable[T]], *args: object) -> T:
        probe = self._admit()
        try:
            result = await fn(*args)
        except AcquirerUnavailable:
            self._record(True, probe)
            raise
        except AcquirerRejected:
            self._record(False, probe)  # a refusal is an answer: the bank is up
            raise
        except BaseException:
            if probe:
                self._probing = False  # cancelled or a bug: let the next call probe again
            raise
        self._record(False, probe)
        return result


class GuardedAcquirer:
    """An ``Acquirer`` whose every call goes through a ``CircuitBreaker``.

    Any new method added to the Acquirer protocol must be
    wrapped here the same way: ``return await self.breaker.call(self._inner.method, args...)``.
    """

    def __init__(self, inner: Acquirer, breaker: CircuitBreaker) -> None:
        self._inner = inner
        self.breaker = breaker

    async def authorize(
        self,
        request_id: str,
        amount: int,
        currency: str,
        payment_id: str | None = None,
        merchant_id: str | None = None,
    ) -> AcquirerResult:
        return await self.breaker.call(
            self._inner.authorize, request_id, amount, currency, payment_id, merchant_id
        )

    async def report(
        self, kind: Literal["capture", "refund", "void"], request_id: str, body: dict[str, object]
    ) -> None:
        await self.breaker.call(self._inner.report, kind, request_id, body)

    async def lookup(self, request_id: str) -> AcquirerResult | None:
        return await self.breaker.call(self._inner.lookup, request_id)

    async def aclose(self) -> None:
        close = getattr(self._inner, "aclose", None)
        if close is not None:
            await close()
