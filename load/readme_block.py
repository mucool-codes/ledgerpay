"""The README's two results blocks, built only from saved files in ``docs/results``."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

RESULTS = Path(__file__).resolve().parent.parent / "docs" / "results"
KILLED = {
    "outbox-relay": "outbox relay",
    "webhook-dispatcher": "webhook dispatcher",
    "payments-api": "payments API",
}
STEPS = [
    ("load-before", "Before"),
    ("load-after-waste", "Less work per request, 1 process"),
    ("load-after-workers", "The same, with 2 processes"),
    ("load-after-sampling", "The same, recording 1% of traces (a trade, not a fix)"),
]


def _doc(name: str) -> dict[str, Any]:
    return dict(json.loads((RESULTS / f"{name}.json").read_text(encoding="utf-8")))


def _file(name: str) -> str:
    return f"[`{name}.json`](docs/results/{name}.json)"


def _p(op: dict[str, float]) -> str:
    return " / ".join(f"{op[k]:,.0f}" for k in ("p50_ms", "p95_ms", "p99_ms"))


def _rate(doc: dict[str, Any], asked: int) -> dict[str, Any] | None:
    return next((r for r in doc["rates"] if r["payments_per_second_asked"] == asked), None)


def _headline() -> list[str]:
    rows = ["| What was tested | Result | File |", "| --- | --- | --- |"]
    s = _doc("retry-storm")
    rows.append(
        f"| {s['settings']['clients_at_once']:,} clients at once, sending "
        f"{s['settings']['payments']:,} payments {s['settings']['copies_of_each']} times each and "
        f"retrying ({s['clients']['requests_sent']:,} requests) | **{s['duplicate_charges']} "
        f"duplicate charges**; {s['recorded']['payments_captured']:,} payments captured once each "
        f"| {_file('retry-storm')} |"
    )
    b = _doc("retry-storm-before")
    rows.append(
        f"| The same test before a bug it found was fixed ([journal 09b]"
        f"(docs/learn/journal/09-idempotency-under-overload.md)) | "
        f"{b['recorded']['payments_in_database']:,} payments, though only "
        f"{b['settings']['payments']:,} were asked for; "
        f"the extra ones were authorized, not charged: "
        f"{b['duplicate_charges']} charged twice | {_file('retry-storm-before')} |"
    )
    every_trace = _doc("load-after-workers")["highest_rate_held_payments_per_second"]
    final = _doc("load-after-sampling")
    held = final["highest_rate_held_payments_per_second"]
    best = _rate(final, held)
    if best is not None:
        rows.append(
            f"| Highest rate held with p99 under 250 ms | **{held} payments/s** ({held * 2} "
            f"requests/s) for {best['seconds']} s, recording 1% of traces as production does. "
            f"p50 / p95 / p99 in ms: create {_p(best['create'])}, capture {_p(best['capture'])}. "
            f"{best['error_rate']:.2%} errors. Recording every trace: {every_trace} payments/s "
            f"| {_file('load-after-sampling')}, {_file('load-after-workers')} |"
        )
    for service, label in KILLED.items():
        c = _doc(f"chaos-kill-{service}")
        r = c["result"]
        rows.append(
            f"| {label[0].upper() + label[1:]} killed {c['settings']['kills']} times (`SIGKILL`) "
            f"during {r['payments']} payments | **{r['events_lost']} of {r['events']} events lost, "
            f"{r['payments_captured_twice']} payments charged twice** "
            f"| {_file(f'chaos-kill-{service}')} |"
        )
    o = _doc("merchant-outage")
    r = o["result"]
    rows.append(
        f"| Merchant's server down for {o['settings']['down_seconds'] // 60} minutes, real retry "
        f"waits | **{r['events_lost']} of {r['events']} events lost**; the last one arrived "
        f"{r['minutes_until_the_last_event_arrived_after_recovery']:g} minutes after it came back "
        f"| {_file('merchant-outage')} |"
    )
    checked = [
        *(n for n, _ in STEPS),
        "load-after-sampling-repeat",
        "retry-storm",
        "merchant-outage",
    ]
    checked += [f"chaos-kill-{s}" for s in KILLED]
    reports = [_doc(n)["reconciler"]["report"] for n in checked]
    rows.append(
        f"| Ledger against payments and the bank's file, after each of these {len(reports)} runs "
        f"| **{sum(x['mismatch_count'] for x in reports)} mismatches** "
        "| the `reconciler` part of each file |"
    )
    return rows


def _speed() -> list[str]:
    docs = [(label, name, _doc(name)) for name, label in STEPS]
    rates = [r["payments_per_second_asked"] for r in docs[0][2]["rates"]]
    head = ["Capture p99 in ms, at", *(f"{r} payments/s" for r in rates), "Highest held", "File"]
    rows = ["| " + " | ".join(head) + " |", "| " + " | ".join(["---"] * len(head)) + " |"]
    for label, name, doc in docs:
        cells = []
        for asked in rates:
            r = _rate(doc, asked)
            cells.append(
                "not run" if r is None
                else f"{r['capture']['p99_ms']:,.0f}" + ("" if r["held"] else " (missed)")
            )  # fmt: skip
        held = doc["highest_rate_held_payments_per_second"] or "none"
        rows.append(f"| {label} | {' | '.join(cells)} | {held} | {_file(name)} |")
    return rows


def readme_block() -> str:
    m = _doc("load-after-workers")
    machine = m["machine"]
    where = (
        f"Measured on {m['date_utc'][:10]} on a {machine['where'].split(';')[0]} with "
        f"{machine['cpus']} vCPUs ({machine['cpu']}) and {machine['memory_gib']:g} GiB of memory. "
        "Every service, the databases and the load generator shared that one machine. The merchant "
        "outage ran on a GitHub Actions runner."
    )
    target = f"Target, chosen before measuring: {m['settings']['target']}."
    return "\n".join([*_headline(), "", where, "", *_speed(), "", target, ""])


def live_block() -> str:
    """The AWS run. The hand-written text around it says how far to trust it."""
    load = _doc("live-load")
    cpu = _doc("live-cpu")
    ledger = _doc("live-reconciliation")["reconciler"]["report"]
    rows = [
        "| Payments/s | Create p50 / p95 / p99 in ms | Capture p50 / p95 / p99 in ms "
        "| Errors | Target met |",
        "| --- | --- | --- | --- | --- |",
    ]
    for r in load["rates"]:
        rows.append(
            f"| {r['payments_per_second_asked']} | {_p(r['create'])} | {_p(r['capture'])} "
            f"| {r['error_rate']:.2%} | {'yes' if r['held'] else 'no'} |"
        )
    server, database = (max(x["Maximum"] for x in cpu[k]) for k in ("server", "database"))
    rows += [
        "",
        f"Highest processor use during the run: server {server:.0f}%, database {database:.0f}%. "
        f"The ledger check afterwards found **{ledger['mismatch_count']} mismatches in "
        f"{ledger['payments_checked']:,} payments**.",
        "",
        f"Files: {_file('live-load')}, {_file('live-cpu')}, {_file('live-reconciliation')}.",
        "",
    ]
    return "\n".join(rows)
