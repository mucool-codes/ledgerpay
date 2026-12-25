"""Tell the bank about captures, refunds and voids, without ever losing one (ADR 011).

The report is a row written in the same commit as the money change. The request tries to send
it straight away; this module's job sends whatever is still open later: after a bank outage,
an open circuit breaker, or a crash between the commit and the call. Sending is
at-least-once and the bank is idempotent on the request id, so the effect is once.
"""

from __future__ import annotations

import asyncio

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from libs.common.logging import get_logger
from services.payments_api.acquirer import Acquirer, AcquirerRejected, AcquirerUnavailable
from services.payments_api.repositories import reports as repo
from services.payments_api.repositories.reports import ReportKind

log = get_logger("payments_api.reports")


class ReportSender:
    def __init__(
        self,
        factory: async_sessionmaker[AsyncSession],
        acquirer: Acquirer,
        first_retry_seconds: float = 15.0,
        max_retry_seconds: float = 60.0,
    ) -> None:
        self._factory = factory
        self._acquirer = acquirer
        self._first = first_retry_seconds
        self._max = max_retry_seconds

    async def enqueue(
        self,
        session: AsyncSession,
        report_id: str,
        kind: ReportKind,
        payment_id: str,
        amount: int | None = None,
    ) -> None:
        await repo.enqueue(session, report_id, kind, payment_id, amount, self._first)

    async def send_now(self, report_id: str) -> None:
        """Best effort, right after the commit. The money has already moved, so nothing that
        goes wrong here may reach the merchant; the job picks the row up later."""
        try:
            await self._send_one(report_id)
        except Exception as exc:
            log.error("acquirer_report_deferred", report_id=report_id, error=type(exc).__name__)

    async def send_due(self) -> int:
        """Send every report that is due. Returns how many got an answer. Stops at the first
        sign that the bank is down instead of trying the whole backlog against it."""
        answered = 0
        while await self._send_one() == "answered":
            answered += 1
        return answered

    async def _send_one(self, report_id: str | None = None) -> str:
        async with self._factory() as s, s.begin():
            report = await repo.claim(s, self._first, self._max, report_id)
        if report is None:
            return "nothing"
        # No transaction is open during the call, so a slow bank holds no locks.
        try:
            await self._acquirer.report(report.kind, report.id, report.body())
        except AcquirerUnavailable as exc:
            log.warning("acquirer_report_failed", report_id=report.id, error=str(exc))
            async with self._factory() as s, s.begin():
                await repo.note_failure(s, report.id, str(exc))
            return "unavailable"
        except AcquirerRejected as exc:
            log.error("acquirer_report_rejected", report_id=report.id, error=str(exc))
            async with self._factory() as s, s.begin():
                await repo.mark_rejected(s, report.id, str(exc))
            return "answered"
        async with self._factory() as s, s.begin():
            await repo.mark_delivered(s, report.id)
        return "answered"

    async def run_forever(self, interval: float) -> None:
        while True:
            try:
                await self.send_due()
            except Exception as exc:
                log.error("report_pass_failed", error=type(exc).__name__)
            await asyncio.sleep(interval)
