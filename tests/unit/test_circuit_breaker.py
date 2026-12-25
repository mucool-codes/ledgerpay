"""Circuit breaker: opens at 50% failures over 20 calls, fails fast, probes after 30 s."""

from __future__ import annotations

import pytest

from services.payments_api.acquirer import AcquirerResult, AcquirerUnavailable
from services.payments_api.resilience import AcquirerCircuitOpen, CircuitBreaker, GuardedAcquirer


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


class Bank:
    def __init__(self) -> None:
        self.calls = 0
        self.fail = False

    async def authorize(self, request_id: str, amount: int, currency: str) -> AcquirerResult:
        self.calls += 1
        if self.fail:
            raise AcquirerUnavailable("down")
        return AcquirerResult("declined", None, "card_declined")  # a decline is not a failure

    async def lookup(self, request_id: str) -> AcquirerResult | None:
        return None


def make() -> tuple[GuardedAcquirer, Bank, Clock]:
    clock, bank = Clock(), Bank()
    breaker = CircuitBreaker(window=20, failure_ratio=0.5, open_seconds=30, clock=clock)
    return GuardedAcquirer(bank, breaker), bank, clock


async def fail_once(g: GuardedAcquirer) -> None:
    with pytest.raises(AcquirerUnavailable):
        await g.authorize("p", 1, "INR")


async def test_declines_never_open_the_breaker() -> None:
    g, bank, _ = make()
    for _ in range(100):
        assert (await g.authorize("p", 1, "INR")).status == "declined"
    assert g.breaker.state == "closed"


async def test_opens_after_half_of_twenty_calls_fail_then_fails_fast() -> None:
    g, bank, _ = make()
    for _ in range(10):
        await g.authorize("p", 1, "INR")
    bank.fail = True
    for _ in range(9):
        await fail_once(g)
    assert g.breaker.state == "closed"  # 19 calls so far: the window is not full yet
    await fail_once(g)  # call 20: 10 of 20 failed = 50%
    assert g.breaker.state == "open"
    before = bank.calls
    with pytest.raises(AcquirerCircuitOpen) as err:
        await g.authorize("p", 1, "INR")
    assert bank.calls == before  # the bank was not called
    assert err.value.retry_after_seconds == 30
    assert isinstance(err.value, AcquirerUnavailable)  # existing handling still applies


async def test_below_threshold_stays_closed() -> None:
    g, bank, _ = make()
    for _ in range(11):
        await g.authorize("p", 1, "INR")
    bank.fail = True
    for _ in range(9):  # 9 of 20 = 45%
        await fail_once(g)
    assert g.breaker.state == "closed"


async def _open(g: GuardedAcquirer, bank: Bank) -> None:
    bank.fail = True
    for _ in range(20):
        await fail_once(g)
    assert g.breaker.state == "open"


async def test_probe_after_thirty_seconds_closes_on_success() -> None:
    g, bank, clock = make()
    await _open(g, bank)
    clock.now += 29
    with pytest.raises(AcquirerCircuitOpen):
        await g.authorize("p", 1, "INR")
    clock.now += 1.1
    assert g.breaker.state == "half_open"
    bank.fail = False
    await g.authorize("p", 1, "INR")
    assert g.breaker.state == "closed"
    await g.authorize("p", 1, "INR")  # and it takes traffic again


async def test_failed_probe_reopens_for_another_period() -> None:
    g, bank, clock = make()
    await _open(g, bank)
    clock.now += 31
    await fail_once(g)  # the probe fails
    assert g.breaker.state == "open"
    clock.now += 29
    with pytest.raises(AcquirerCircuitOpen):
        await g.authorize("p", 1, "INR")


async def test_only_one_probe_at_a_time() -> None:
    import asyncio

    g, bank, clock = make()
    await _open(g, bank)
    clock.now += 31
    gate = asyncio.Event()

    async def slow(request_id: str, amount: int, currency: str) -> AcquirerResult:
        await gate.wait()
        return AcquirerResult("approved", "x")

    bank.authorize = slow  # type: ignore[method-assign]
    probe = asyncio.create_task(g.authorize("p", 1, "INR"))
    await asyncio.sleep(0)
    with pytest.raises(AcquirerCircuitOpen):
        await g.authorize("p", 1, "INR")  # second caller is refused while the probe runs
    gate.set()
    await probe
    assert g.breaker.state == "closed"
