"""One reconciliation run: ledger against payments, and (optionally) against the bank's file.

The run is read-only. All database reads happen in one REPEATABLE READ snapshot, so a payment
captured while the job runs cannot make the ledger and the payments table look out of step.
The settlement file is fetched *before* the snapshot and payments touched in the last
``grace_seconds`` are left out of the settlement comparison: the file can only be older than
the snapshot, never newer.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from datetime import UTC, datetime

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from libs.common.logging import get_logger

from .ledger_checks import (
    check_payment,
    check_totals,
    load_ledger_totals,
    load_payment_facts,
    load_unbalanced_transactions,
)
from .models import Mismatch, Report
from .settlement import compare_settlement, parse_settlement

log = get_logger("reconciler")

SettlementLoader = Callable[[], Awaitable[str]]

# The JSON report has them all; the log keeps the first few so a bad night cannot flood it.
MAX_LOGGED_MISMATCHES = 50


async def run_reconciliation(
    engine: AsyncEngine,
    load_settlement: SettlementLoader | None,
    *,
    grace_seconds: int = 60,
) -> Report:
    """Run every check. ``load_settlement=None`` checks the ledger only (and says so)."""
    started = datetime.now(UTC)

    # The cutoff uses the database's clock, the same clock that stamps payments.updated_at.
    async with engine.connect() as c:
        recent_after: datetime = (
            await c.execute(
                text("SELECT now() - make_interval(secs => :g)"), {"g": float(grace_seconds)}
            )
        ).scalar_one()

    content = await load_settlement() if load_settlement is not None else None

    async with engine.connect() as conn:
        await conn.execution_options(isolation_level="REPEATABLE READ")
        async with conn.begin():
            await conn.execute(text("SET TRANSACTION READ ONLY"))
            facts = await load_payment_facts(conn)
            mismatches: list[Mismatch] = await load_unbalanced_transactions(conn)
            txn_count, debits, credits = await load_ledger_totals(conn)

    mismatches.extend(check_totals(debits, credits))
    for f in facts:
        mismatches.extend(check_payment(f))

    rows_n, fmt, skipped = 0, "none", 0
    if content is not None:
        rows, bad_rows, fmt = parse_settlement(content)
        rows_n = len(rows) + len(bad_rows)
        mismatches.extend(bad_rows)
        found, skipped = compare_settlement(rows, facts, recent_after=recent_after)
        mismatches.extend(found)

    report = Report(
        started_at=started,
        finished_at=datetime.now(UTC),
        payments_checked=len(facts),
        ledger_transactions_checked=txn_count,
        settlement_checked=content is not None,
        settlement_rows=rows_n,
        settlement_format=fmt,
        payments_skipped_recent=skipped,
        mismatches=mismatches,
    )
    for m in mismatches[:MAX_LOGGED_MISMATCHES]:
        log.warning("reconciliation_mismatch", **m.to_dict())
    log.info(
        "reconciliation_finished",
        result="pass" if report.passed else "fail",
        payments=report.payments_checked,
        mismatches=len(mismatches),
        by_kind=report.counts_by_kind(),
    )
    return report
