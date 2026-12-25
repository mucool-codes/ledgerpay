"""The merchant's server is down for ten full minutes, with the real retry waits.

Nothing is shortened: the dispatcher runs its production schedule (about 10 s, 1 min, 5 min,
30 min). So this takes about 50 minutes and only runs when asked: ``make chaos-outage``.
Every event must arrive after the server comes back, once in effect, and none may be
dead-lettered.
"""

from __future__ import annotations

import os
import time
from collections import Counter

import httpx
import pytest

from load import stack
from services.webhook_dispatcher.backoff import DEFAULT_DELAYS, JITTER
from tests.chaos.traffic import Traffic

DOWN_SECONDS = int(os.environ.get("OUTAGE_SECONDS", "600"))
PAYMENTS_PER_SECOND = 0.5
# An attempt starts a little after it is due: polling, the queue, and up to 5 s for the attempt.
LATE_SECONDS = 15


@pytest.mark.skipif(os.environ.get("CHAOS_OUTAGE") != "1", reason="run with `make chaos-outage`")
def test_ten_minutes_of_merchant_downtime_delays_events_but_loses_none(
    merchants: list[dict[str, str]],
) -> None:
    doc = stack.provenance("tests/chaos/test_outage.py")
    assert "WEBHOOK_RETRY_DELAYS" not in stack.compose("config"), "the real waits must be in use"
    stack.compose("stop", "test-merchant")
    down_at = time.time()
    with Traffic(stack.API, merchants, f"outage-{int(down_at)}", PAYMENTS_PER_SECOND) as traffic:
        time.sleep(DOWN_SECONDS)
    stack.compose("start", "test-merchant")
    up_at = time.time()
    print(f"down for {up_at - down_at:.0f}s, {len(traffic.payments)} payments; now waiting")
    stack.wait_until("the merchant's server", _receiver_is_up, 60)
    # The longest possible wait left is the 30-minute one, plus jitter.
    drained = stack.wait_drained(DEFAULT_DELAYS[3] * (1 + JITTER) + 600)

    mine = ",".join(f"'{m['id']}'" for m in merchants)
    events = {
        r[0]
        for r in stack.sql(
            f"SELECT id FROM payments.outbox WHERE payload->>'merchant_id' IN ({mine})"
        )
    }
    effects = Counter(
        e["event_id"]
        for e in httpx.get(f"{stack.RECEIVER}/control/effects", timeout=30).json()
        if e["event_id"] in events
    )
    attempts = stack.sql(
        "SELECT event_id, attempt, status, extract(epoch FROM created_at)"
        f" FROM webhooks.webhook_deliveries WHERE merchant_id IN ({mine}) ORDER BY event_id, attempt"
    )
    waits: dict[int, list[float]] = {}
    for before, after in zip(attempts, attempts[1:], strict=False):
        if before[0] == after[0]:
            waits.setdefault(int(before[1]), []).append(float(after[3]) - float(before[3]))
    needed = Counter(int(a[1]) for a in attempts if a[2] == "succeeded")
    delivered_after = [float(a[3]) - up_at for a in attempts if a[2] == "succeeded"]
    reconciled = stack.reconcile()

    checks = {
        "the server was down for the full time": up_at - down_at >= DOWN_SECONDS,
        "every request got a final answer": not traffic.unfinished,
        "no event got through while the server was down": min(delivered_after) >= -1,
        "every event took effect exactly once": all(effects[e] == 1 for e in events),
        "nothing was dead-lettered": all(a[2] != "dead_lettered" for a in attempts),
        "every wait followed the real schedule": all(
            DEFAULT_DELAYS[n - 1] * (1 - JITTER) - 1
            <= wait
            <= DEFAULT_DELAYS[n - 1] * (1 + JITTER) + LATE_SECONDS
            for n, found in waits.items()
            for wait in found
        ),
        "the reconciler finds zero mismatches": reconciled["exit_code"] == 0,
    }
    doc["settings"] = {
        "down_seconds": DOWN_SECONDS,
        "payments_per_second": PAYMENTS_PER_SECOND,
        "retry_waits_seconds": list(DEFAULT_DELAYS),
        "jitter": JITTER,
    }
    doc["result"] = {
        "payments": len(traffic.payments),
        "events": len(events),
        "events_lost": sum(1 for e in events if effects[e] == 0),
        "delivered_on_attempt": {str(k): v for k, v in sorted(needed.items())},
        "seconds_waited_after_attempt": {
            str(n): {"shortest": round(min(w)), "longest": round(max(w)), "count": len(w)}
            for n, w in sorted(waits.items())
        },
        "minutes_until_the_last_event_arrived_after_recovery": round(max(delivered_after) / 60, 1),
        "seconds_to_drain": round(drained, 1),
    }
    doc["reconciler"] = reconciled
    doc["checks"] = checks
    stack.save("merchant-outage", doc)
    assert all(checks.values()), {k: v for k, v in checks.items() if not v}


def _receiver_is_up() -> bool:
    try:
        return httpx.get(f"{stack.RECEIVER}/healthz", timeout=2).status_code == 200
    except httpx.HTTPError:
        return False
