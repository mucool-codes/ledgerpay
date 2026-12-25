"""Command line for the reconciler.

    python -m services.reconciler run        # once; exit 0 pass, 1 mismatches, 2 could not run
    python -m services.reconciler nightly    # every day at --at (UTC), forever

``run`` is what to call after a load test. It prints the report as JSON and, with ``--report``,
also saves it. It never changes the database.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import structlog

from libs.common.config import get_settings
from libs.common.db import make_engine
from libs.common.logging import configure_logging, get_logger

from .job import SettlementLoader, run_reconciliation
from .models import Report
from .settlement import SettlementFormatError

log = get_logger("reconciler")

EXIT_PASS, EXIT_MISMATCH, EXIT_ERROR = 0, 1, 2


def seconds_until(now: datetime, hour: int, minute: int) -> float:
    """Seconds from ``now`` to the next ``hour:minute`` UTC (a full day if it is that time now)."""
    target = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if target <= now:
        target += timedelta(days=1)
    return (target - now).total_seconds()


def http_loader(url: str) -> SettlementLoader:
    async def load() -> str:
        async with httpx.AsyncClient(timeout=30) as client:
            resp = await client.get(url)
            resp.raise_for_status()
            return resp.text

    return load


def file_loader(path: str) -> SettlementLoader:
    async def load() -> str:
        return await asyncio.to_thread(Path(path).read_text, encoding="utf-8")

    return load


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="python -m services.reconciler", description=__doc__)
    sub = p.add_subparsers(dest="command", required=True)
    for name in ("run", "nightly"):
        s = sub.add_parser(name)
        src = s.add_mutually_exclusive_group()
        src.add_argument("--settlement-url", help="default: <LEDGERPAY_ACQUIRER_URL>/v1/settlement")
        src.add_argument("--settlement-file", help="read the bank's CSV from a file instead")
        src.add_argument(
            "--no-settlement",
            action="store_true",
            help="check the ledger against payments only; the report says the file was skipped",
        )
        s.add_argument("--grace-seconds", type=int, default=60)
        s.add_argument("--database-url", help="default: LEDGERPAY_DATABASE_URL")
        s.add_argument(
            "--report",
            help="where to save the JSON report; for nightly, a directory (one file per day)",
        )
        if name == "nightly":
            s.add_argument("--at", default="02:00", help="HH:MM UTC, default 02:00")
    return p


def _loader(args: argparse.Namespace) -> SettlementLoader | None:
    if args.no_settlement:
        return None
    if args.settlement_file:
        return file_loader(args.settlement_file)
    url = args.settlement_url or get_settings().acquirer_url.rstrip("/") + "/v1/settlement"
    return http_loader(url)


async def run_once(args: argparse.Namespace) -> tuple[Report | None, int]:
    engine = make_engine(args.database_url)
    try:
        report = await run_reconciliation(engine, _loader(args), grace_seconds=args.grace_seconds)
    except (httpx.HTTPError, OSError, SettlementFormatError) as exc:
        # Could not get or read the bank's file. That is not "no mismatches": say so and fail.
        log.error("reconciliation_could_not_run", error=f"{type(exc).__name__}: {exc}")
        return None, EXIT_ERROR
    finally:
        await engine.dispose()
    return report, EXIT_PASS if report.passed else EXIT_MISMATCH


def _save(report: Report, target: str, *, directory: bool) -> None:
    path = Path(target)
    if directory:
        path.mkdir(parents=True, exist_ok=True)
        path = path / f"reconciliation-{report.started_at:%Y%m%d}.json"
    else:
        path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(report.to_dict(), indent=2) + "\n", encoding="utf-8")


async def nightly(args: argparse.Namespace) -> None:
    hour, minute = (int(x) for x in args.at.split(":"))
    while True:
        wait = seconds_until(datetime.now(UTC), hour, minute)
        log.info("reconciler_sleeping", seconds=int(wait), next_run_utc=args.at)
        await asyncio.sleep(wait)
        report, code = await run_once(args)
        if report is not None and args.report:
            _save(report, args.report, directory=True)
        if code != EXIT_PASS:
            log.error("reconciliation_failed", exit_code=code)


def _logs_to_stderr() -> None:
    """Send log lines to stderr. (The shared logging setup writes to stdout.)"""
    logging.basicConfig(stream=sys.stderr, format="%(message)s", force=True)
    # Looked up per log line, so a replaced sys.stderr (as under pytest) is never a closed file.
    structlog.configure(logger_factory=lambda *_: structlog.PrintLogger(file=sys.stderr))


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    configure_logging("reconciler")
    _logs_to_stderr()  # stdout is for the JSON report only, so a script can parse it
    if args.command == "nightly":
        asyncio.run(nightly(args))
        return EXIT_PASS
    report, code = asyncio.run(run_once(args))
    if report is not None:
        if args.report:
            _save(report, args.report, directory=False)
        print(json.dumps(report.to_dict(), indent=2))
    return code


if __name__ == "__main__":
    sys.exit(main())
