"""Cancelling a background job must end it, or shutdown hangs until the process is killed."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from services.payments_api.services import resolver
from services.payments_api.services.reports import ReportSender


@pytest.mark.parametrize("job", ["resolver", "reports"])
async def test_a_sleeping_job_stops_when_cancelled(
    job: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    passes = 0

    async def one_pass(*_: Any) -> int:
        nonlocal passes
        passes += 1
        return 0

    nothing: Any = None
    if job == "resolver":
        monkeypatch.setattr(resolver, "resolve_once", one_pass)
        task = asyncio.create_task(resolver.run_forever(nothing, nothing, 60, 0))
    else:
        monkeypatch.setattr(ReportSender, "send_due", one_pass)
        task = asyncio.create_task(ReportSender(nothing, nothing).run_forever(60))
    await asyncio.sleep(0.05)
    assert passes == 1  # it is now in its sleep
    task.cancel()
    done, _ = await asyncio.wait({task}, timeout=1)
    if not done:
        task.cancel()  # do not leave it behind for the next test
    assert done and task.cancelled()
