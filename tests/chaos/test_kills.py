"""Kill a service with SIGKILL, three times, while payments keep arriving. Then count.

What must hold afterwards, for the relay, the dispatcher and the API alike:

* no event is lost: every event reached the merchant, and took effect exactly once;
* no payment is charged twice: one payment, one bank authorization and one ledger capture per
  idempotency key, and the ledger holds exactly the money the client asked to move;
* the reconciler, which compares the ledger with the bank's own file, finds nothing.

Each test also proves that the kill hurt. A chaos test that passes because nothing broke is worse
than none.
"""

from __future__ import annotations

import time
from collections import Counter

import httpx
import pytest

from load import stack
from tests.chaos.traffic import Traffic

KILLS = 3
SECONDS_DOWN = 4.0
SECONDS_BETWEEN = 5.0
PAYMENTS_PER_SECOND = 6.0


def _in(ids: list[str]) -> str:
    return ",".join(f"'{i}'" for i in ids)


@pytest.mark.parametrize("victim", ["outbox-relay", "webhook-dispatcher", "payments-api"])
def test_killing_a_service_loses_no_event_and_charges_nobody_twice(
    victim: str, merchants: list[dict[str, str]]
) -> None:
    doc = stack.provenance("tests/chaos/test_kills.py")
    started = time.monotonic()
    ignored_before = stack.receiver_summary()["duplicates_acknowledged"]
    damage: list[dict[str, int]] = []
    with Traffic(stack.API, merchants, f"chaos-{int(time.time())}", PAYMENTS_PER_SECOND) as traffic:
        for _ in range(KILLS):
            time.sleep(SECONDS_BETWEEN)
            stack.kill(victim)
            time.sleep(SECONDS_DOWN)
            damage.append(stack.backlog())  # what is stuck while the service is dead
            stack.start(victim)
        time.sleep(SECONDS_BETWEEN)
    drained = stack.wait_drained(180)

    mine = _in([m["id"] for m in merchants])
    paid = {p.id: p for p in traffic.payments}
    rows = stack.sql(
        "SELECT p.id, p.captured_amount, p.refunded_amount,"
        " (SELECT count(*) FROM payments.ledger_transactions t"
        "   WHERE t.payment_id = p.id AND t.kind = 'capture'),"
        " (SELECT count(*) FROM payments.ledger_transactions t"
        "   WHERE t.payment_id = p.id AND t.kind = 'refund')"
        f" FROM payments.payments p WHERE p.merchant_id IN ({mine})"
    )
    recorded = {r[0]: (int(r[1]), int(r[2]), int(r[3]), int(r[4])) for r in rows}
    authorizations = Counter(
        c["request_id"] for c in stack.bank_calls() if c["request_id"] in recorded
    )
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
    ignored = stack.receiver_summary()["duplicates_acknowledged"] - ignored_before
    reconciled = stack.reconcile()

    checks = {
        "every request got a final answer": not traffic.unfinished,
        "one payment per idempotency key": set(recorded) == set(paid),
        "one bank authorization per payment": all(authorizations[p] == 1 for p in recorded),
        "one ledger capture per payment, for the right amount": all(
            recorded[p][0] == paid[p].amount and recorded[p][2] == 1 for p in recorded if p in paid
        ),
        "every refund posted once, for the right amount": all(
            recorded[p][1] == paid[p].refunded and recorded[p][3] == (paid[p].refunded > 0)
            for p in recorded
            if p in paid
        ),
        "every event took effect exactly once": all(effects[e] == 1 for e in events),
        "the reconciler finds zero mismatches": reconciled["exit_code"] == 0,
    }
    if victim == "payments-api":
        hurt = sum(n for a, n in traffic.answers.items() if a.startswith("no answer"))
        checks["the kills were felt: some requests got no answer"] = hurt > 0
    else:
        stuck = "unpublished_events" if victim == "outbox-relay" else "undelivered_events"
        checks[f"the kills were felt: {stuck} piled up each time"] = all(d[stuck] for d in damage)

    doc["settings"] = {
        "victim": victim,
        "signal": "SIGKILL",
        "kills": KILLS,
        "seconds_down_each_time": SECONDS_DOWN,
        "payments_per_second": PAYMENTS_PER_SECOND,
        "api": stack.api_settings(),
    }
    doc["result"] = {
        "payments": len(recorded),
        "events": len(events),
        "events_lost": sum(1 for e in events if effects[e] == 0),
        "payments_captured_twice": sum(1 for r in recorded.values() if r[2] > 1),
        "answers_seen_by_the_client": dict(sorted(traffic.answers.items())),
        "repeated_requests": traffic.repeated_requests,
        "stuck_while_down": damage,
        "seconds_to_drain_afterwards": round(drained, 1),
        "duplicate_webhooks_the_merchant_ignored": ignored,
        "seconds_total": round(time.monotonic() - started, 1),
    }
    doc["reconciler"] = reconciled
    doc["checks"] = checks
    stack.save(f"chaos-kill-{victim}", doc)
    assert all(checks.values()), {k: v for k, v in checks.items() if not v}
