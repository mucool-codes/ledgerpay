"""Rebuild one trace from the services' JSON logs and print it as a tree.

    docker compose -f infra/docker-compose.yml logs --no-log-prefix payments-api outbox-relay \\
        webhook-dispatcher | python3 scripts/show_trace.py --payment pay_...

``--payment`` prints every trace that touched the payment (each API call on it is its own
trace). ``--require a,b`` exits 1 unless a single trace contains spans from all those services;
CI uses it to prove that one trace runs from the API to the webhook.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import defaultdict
from collections.abc import Iterable
from typing import Any

SpanLine = dict[str, Any]


def read_spans(lines: Iterable[str]) -> dict[str, list[SpanLine]]:
    traces: dict[str, list[SpanLine]] = defaultdict(list)
    for line in lines:
        try:
            doc = json.loads(line[line.index("{") :])  # tolerate a "service | " prefix
        except ValueError:
            continue
        if isinstance(doc, dict) and doc.get("event") == "span":
            traces[doc["trace_id"]].append(doc)
    return traces


def for_payment(traces: dict[str, list[SpanLine]], payment_id: str) -> dict[str, list[SpanLine]]:
    return {
        t: spans
        for t, spans in traces.items()
        if any(s["attributes"].get("payment_id") == payment_id for s in spans)
    }


def render(spans: list[SpanLine]) -> str:
    """Indented by parent. Offsets are from the trace's first span; each service stamps its own
    clock, so offsets between machines are only as good as their clocks agree."""
    spans = sorted(spans, key=lambda s: s["start_ns"])
    known = {s["span_id"] for s in spans}
    children: dict[str | None, list[SpanLine]] = defaultdict(list)
    for s in spans:
        # A parent that is not in the logs must not hide its children.
        children[s["parent_id"] if s["parent_id"] in known else None].append(s)
    origin = spans[0]["start_ns"]
    out: list[str] = []

    def walk(parent: str | None, depth: int) -> None:
        for s in children[parent]:
            offset = (s["start_ns"] - origin) / 1e6
            label = "  " * depth + s["name"]
            extra = s["attributes"].get("event_type", "")
            bad = "  ERROR" if s["status"] == "error" else ""
            out.append(
                f"{offset:9.1f} ms  {s['duration_ms']:8.1f} ms  {s['service']:<18} {label} {extra}{bad}"
            )
            walk(s["span_id"], depth + 1)

    walk(None, 0)
    return "\n".join(out)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else None)
    who = ap.add_mutually_exclusive_group(required=True)
    who.add_argument("--payment")
    who.add_argument("--trace")
    ap.add_argument("--require", default="", help="comma-separated services one trace must have")
    args = ap.parse_args()
    traces = read_spans(sys.stdin)
    if args.payment:
        traces = for_payment(traces, args.payment)
    else:
        traces = {t: s for t, s in traces.items() if t == args.trace}
    for trace_id, spans in sorted(traces.items(), key=lambda kv: min(s["start_ns"] for s in kv[1])):
        print(f"trace {trace_id}\n    start       took     service            span")
        print(render(spans) + "\n")
    needed = {s for s in args.require.split(",") if s}
    if not any(needed <= {s["service"] for s in spans} for spans in traces.values()):
        print(f"no single trace has spans from all of: {sorted(needed)}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
