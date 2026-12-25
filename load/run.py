"""Run the load tests and save what happened, good or bad.

    python -m load.run rates --rates 10,20,40 --name load-local     # fixed request rates
    python -m load.run storm --name retry-storm                     # 10,000 clients, retrying
    python -m load.run idle --name idle-production                  # see load/idle_production.sh

Needs the Compose stack (``make load`` starts it). Each run writes one JSON file into
``docs/results/`` with the date, commit, machine and settings next to the numbers, waits for the
system to finish its work, and then runs the reconciler. Exit code 1 means a money check failed.
A missed latency target is a result, not an error, and is saved as such.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
import time
from contextlib import nullcontext
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from load import stack

K6_IMAGE = "grafana/k6:2.4.0"
# Chosen before the first measurement (see journal 09).
TARGET_P99_MS = 250.0
TARGET_ERROR_RATE = 0.001
MERCHANT_RPS = 80  # stay under the default limit of 100 requests per second per API key


@dataclass
class Live:
    """A deployed system to test instead of the local stack. Used by ``load/live.py``."""

    api: str
    machine: str
    merchants: list[dict[str, str]]


def merchants_needed(rates: str) -> int:
    return max(2, -(-max(int(r) for r in rates.split(",")) * 2 // MERCHANT_RPS))


def k6(script: str, env: dict[str, Any], merchants: list[dict[str, str]], net: str) -> Any:
    """Run one k6 script in a container next to the stack and return its summary."""
    with tempfile.TemporaryDirectory() as work:
        Path(work, "merchants.json").write_text(json.dumps(merchants))
        # On Linux k6 must write the summary as us. Windows has no user ids and needs none.
        user = ["--user", f"{os.getuid()}:{os.getgid()}"] if hasattr(os, "getuid") else []
        cmd = ["docker", "run", "--rm", "--network", net, *user,
               "-v", f"{work}:/work", "-v", f"{stack.ROOT / 'load'}:/scripts:ro"]  # fmt: skip
        for k, v in env.items():
            cmd += ["-e", f"{k}={v}"]
        done = subprocess.run(
            [*cmd, K6_IMAGE, "run", "--quiet", f"/scripts/{script}"], capture_output=True, text=True
        )
        summary = Path(work, "summary.json")
        if not summary.exists():
            raise RuntimeError(f"k6 failed:\n{done.stdout[-1500:]}\n{done.stderr[-3000:]}")
        return json.loads(summary.read_text())["metrics"]


def _value(metrics: Any, name: str, field: str) -> float:
    return float(metrics.get(name, {}).get("values", {}).get(field, 0) or 0)


def _latency(metrics: Any, op: str) -> dict[str, float]:
    v = metrics[f"http_req_duration{{scenario:measured,op:{op}}}"]["values"]
    return {
        "requests": int(v["count"]),
        **{
            out: round(v[k], 1)
            for out, k in (
                ("p50_ms", "med"),
                ("p95_ms", "p(95)"),
                ("p99_ms", "p(99)"),
                ("max_ms", "max"),
            )
        },
    }


def one_rate(
    rate: int, args: argparse.Namespace, merchants: list[dict[str, str]]
) -> dict[str, Any]:
    env = {"API": args.k6_api, "RATE": rate, "RUN": f"{args.name}-{rate}-{int(time.time())}",
           "WARMUP": f"{args.warmup}s", "DURATION": f"{args.seconds}s"}  # fmt: skip
    with nullcontext() if args.live else stack.CpuMeter() as cpu:
        m = k6("payments.js", env, merchants, args.network)
    reqs = _value(m, "http_reqs{scenario:measured}", "count")
    out = {
        "payments_per_second_asked": rate,
        "requests_per_second_asked": rate * 2,
        "seconds": args.seconds,
        "requests_sent": int(reqs),
        "create": _latency(m, "create"),
        "capture": _latency(m, "capture"),
        "error_rate": round(_value(m, "http_req_failed{scenario:measured}", "rate"), 5),
        "unexpected_responses": int(_value(m, "unexpected_responses{scenario:measured}", "count")),
        "dropped_iterations": int(_value(m, "dropped_iterations{scenario:measured}", "count")),
    }
    if cpu is not None:
        out["machine_cpu_busy_percent"] = cpu.machine_busy_percent
        out["cores_in_use"] = cpu.cores()
        everything = _value(m, "http_reqs", "count")  # warm-up included: the meter saw it too
        out["api_cpu_ms_per_request"] = round(
            1000 * cpu.cpu_seconds["payments-api"] / max(everything, 1), 1
        )
    out["held"] = (
        max(out["create"]["p99_ms"], out["capture"]["p99_ms"]) < TARGET_P99_MS
        and out["error_rate"] < TARGET_ERROR_RATE
        and out["unexpected_responses"] == 0
        and out["dropped_iterations"] == 0
    )
    print(
        f"{rate:>4} payments/s: create p99 {out['create']['p99_ms']} ms, capture p99 "
        f"{out['capture']['p99_ms']} ms, errors {out['error_rate']:.3%}, dropped "
        f"{out['dropped_iterations']}, target {'met' if out['held'] else 'MISSED'}"
    )
    return out


def rates(args: argparse.Namespace) -> int:
    wanted = [int(r) for r in args.rates.split(",")]
    if args.live:
        merchants = args.live.merchants
    else:
        merchants = stack.create_merchants(merchants_needed(args.rates))
        stack.send_webhooks_to_test_merchant(merchants)
    doc = stack.provenance("load/run.py rates (load/payments.js)")
    doc["settings"] = {
        "target": f"p99 under {TARGET_P99_MS:.0f} ms for create and for capture, errors under "
        f"{TARGET_ERROR_RATE:.1%}, no dropped iterations",
        "one_payment_is": "one create request, then one capture request",
        "api_keys": len(merchants),
        "warmup_seconds": args.warmup,
        "k6": K6_IMAGE,
    }
    if args.live:
        doc["machine"] = {"where": args.live.machine}
    else:
        doc["settings"]["api"] = stack.api_settings()
    doc["note"] = args.note
    doc["rates"] = []
    for rate in wanted:
        entry = one_rate(rate, args, merchants)
        if not args.live:
            entry["seconds_to_drain_afterwards"] = round(stack.wait_drained(900), 1)
        doc["rates"].append(entry)
    held = [r["payments_per_second_asked"] for r in doc["rates"] if r["held"]]
    doc["highest_rate_held_payments_per_second"] = max(held, default=None)
    ok = True
    if not args.live:
        doc["reconciler"] = stack.reconcile()
        doc["receiver"] = stack.receiver_summary()
        ok = doc["reconciler"]["exit_code"] == 0
        print(f"reconciler: {len(doc['reconciler']['report']['mismatches'])} mismatches")
    stack.save(args.name, doc)
    return 0 if ok else 1


def _storm_facts(merchants: list[dict[str, str]]) -> dict[str, int]:
    ids = ",".join(f"'{m['id']}'" for m in merchants)
    mine = f"(SELECT id FROM payments.payments WHERE merchant_id IN ({ids}))"
    return {
        "payments_in_database": stack.count(f"SELECT count(*) FROM {mine} p"),
        "payments_captured": stack.count(
            f"SELECT count(*) FROM payments.payments WHERE id IN {mine} AND status = 'captured'"
        ),
        "ledger_capture_transactions": stack.count(
            "SELECT count(*) FROM payments.ledger_transactions"
            f" WHERE kind = 'capture' AND payment_id IN {mine}"
        ),
        "payments_captured_more_than_once": stack.count(
            "SELECT count(*) FROM (SELECT payment_id FROM payments.ledger_transactions"
            f" WHERE kind = 'capture' AND payment_id IN {mine}"
            " GROUP BY payment_id HAVING count(*) > 1) d"
        ),
        "paise_captured_in_ledger": stack.count(
            "SELECT COALESCE(sum(e.amount), 0) FROM payments.ledger_entries e"
            " JOIN payments.ledger_transactions t ON t.id = e.transaction_id"
            f" WHERE e.direction = 'debit' AND t.kind = 'capture' AND t.payment_id IN {mine}"
        ),
    }


def storm(args: argparse.Namespace) -> int:
    merchants = stack.create_merchants(args.merchants)
    stack.send_webhooks_to_test_merchant(merchants)
    run = f"storm-{int(time.time())}"
    doc = stack.provenance("load/run.py storm (load/storm.js)")
    doc["settings"] = {
        "payments": args.payments,
        "copies_of_each": args.copies,
        "clients_at_once": args.payments * args.copies,
        "api_keys": len(merchants),
        "k6": K6_IMAGE,
        "api": stack.api_settings(),
    }
    doc["note"] = args.note
    env = {"API": args.k6_api, "RUN": run, "PAYMENTS": args.payments, "COPIES": args.copies,
           "LEAD_MS": 5000}  # fmt: skip
    began = time.monotonic()
    with stack.CpuMeter() as cpu:
        m = k6("storm.js", env, merchants, args.network)
    clients = args.payments * args.copies
    prefix = "answers{step:"
    doc["clients"] = {
        "seconds": round(time.monotonic() - began, 1),
        "requests_sent": int(_value(m, "http_reqs", "count")),
        "answers": {
            name[len(prefix) : -1].replace(",status:", " "): int(v["values"]["count"])
            for name, v in sorted(m.items())
            if name.startswith(prefix) and v["values"]["count"]
        },
        "got_a_final_answer_to_create": int(_value(m, "finished{step:create}", "count")),
        "got_a_final_answer_to_capture": int(_value(m, "finished{step:capture}", "count")),
        "gave_up": int(_value(m, "gave_up", "count")),
    }
    doc["machine_cpu_busy_percent"] = cpu.machine_busy_percent
    doc["cores_in_use"] = cpu.cores()
    doc["seconds_to_drain_afterwards"] = round(stack.wait_drained(900), 1)
    facts = _storm_facts(merchants)
    bank = [c for c in stack.bank_calls() if c["outcome"] == "approve"]
    ours = {r[0] for r in stack.sql(
        "SELECT p.id FROM payments.payments p WHERE p.merchant_id IN ("
        + ",".join(f"'{m['id']}'" for m in merchants) + ")")}  # fmt: skip
    facts["bank_authorizations"] = sum(1 for c in bank if c["request_id"] in ours)
    expected_paise = sum(10_000 + n for n in range(args.payments))
    facts["paise_expected"] = expected_paise
    doc["recorded"] = facts
    doc["duplicate_charges"] = facts["ledger_capture_transactions"] - args.payments
    doc["reconciler"] = stack.reconcile()
    checks = {
        "every client got a final answer": doc["clients"]["got_a_final_answer_to_capture"]
        == clients,
        "one payment per idempotency key": facts["payments_in_database"] == args.payments,
        "one ledger capture per payment": facts["ledger_capture_transactions"] == args.payments
        and facts["payments_captured_more_than_once"] == 0,
        "one bank authorization per payment": facts["bank_authorizations"] == args.payments,
        "the ledger holds exactly the money asked for": facts["paise_captured_in_ledger"]
        == expected_paise,
        "the reconciler finds zero mismatches": doc["reconciler"]["exit_code"] == 0,
    }
    doc["checks"] = checks
    for name, ok in checks.items():
        print(f"{'ok    ' if ok else 'FAILED'} {name}")
    stack.save(args.name, doc)
    return 0 if all(checks.values()) else 1


def idle(args: argparse.Namespace) -> int:
    """Processor time of whatever Ledgerpay containers are running now. Starts nothing."""
    doc = stack.provenance("load/run.py idle")
    with stack.CpuMeter() as cpu:
        time.sleep(args.seconds)
    cores = cpu.cores()
    doc["note"] = args.note
    doc["settings"] = {"seconds": args.seconds}
    doc["result"] = {
        "cores_in_use_total": round(sum(cpu.cpu_seconds.values()) / cpu.wall_seconds, 3),
        "cores_in_use": cores,
        "machine_cpu_busy_percent": cpu.machine_busy_percent,
    }
    print(json.dumps(doc["result"], indent=1))
    stack.save(args.name, doc)
    return 0


def main(argv: list[str] | None = None, live: Live | None = None) -> int:
    p = argparse.ArgumentParser(prog="python -m load.run", description=__doc__)
    sub = p.add_subparsers(dest="command", required=True)
    r = sub.add_parser("rates")
    r.add_argument("--rates", default="10,20,40", help="payments per second, comma separated")
    r.add_argument("--seconds", type=int, default=60)
    r.add_argument("--warmup", type=int, default=10)
    s = sub.add_parser("storm")
    s.add_argument("--payments", type=int, default=1000)
    s.add_argument("--copies", type=int, default=10)
    s.add_argument("--merchants", type=int, default=100)
    i = sub.add_parser("idle")
    i.add_argument("--seconds", type=int, default=60)
    for x in (r, s, i):
        x.add_argument("--name", required=True, help="file name in docs/results, without .json")
        x.add_argument("--note", default="", help="saved with the result")
    for x in (r, s):
        x.add_argument("--fresh", action="store_true", help="wipe LOCAL Compose data first")
    args = p.parse_args(argv)
    if args.command == "idle":
        return idle(args)
    args.live = live
    args.network = "bridge" if live else stack.PROJECT_NETWORK
    args.k6_api = live.api if live else "http://payments-api:8000"
    if not args.live:
        stack.fresh() if args.fresh else stack.up()
    return rates(args) if args.command == "rates" else storm(args)


if __name__ == "__main__":
    sys.exit(main())
