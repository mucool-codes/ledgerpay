"""Turn saved result files into Markdown tables, so no number is ever copied by hand.

python -m load.summary docs/results/load-*.json     # print tables
python -m load.summary --write README.md            # refresh the README's result blocks
python -m load.summary --check README.md            # exit 1 if a block is out of date
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
RESULTS = ("<!-- results:begin (make results) -->", "<!-- results:end -->")
LIVE = ("<!-- live-results:begin (make results) -->", "<!-- live-results:end -->")

Doc = dict[str, Any]


def _table(head: list[str], rows: list[list[object]]) -> str:
    cells = [head, ["---"] * len(head), *([str(c) for c in row] for row in rows)]
    return "\n".join(f"| {' | '.join(row)} |" for row in cells) + "\n"


def _machine(doc: Doc) -> str:
    m = doc["machine"]
    size = f", {m['cpus']} vCPU, {m['memory_gib']} GiB" if "cpus" in m else ""
    return f"{m['where']}{size}, {doc['date_utc'][:10]}"


def rates_table(doc: Doc) -> str:
    rows: list[list[object]] = []
    for r in doc["rates"]:
        c, k = r["create"], r["capture"]
        rows.append(
            [
                r["payments_per_second_asked"],
                " / ".join(f"{c[p]:g}" for p in ("p50_ms", "p95_ms", "p99_ms")),
                " / ".join(f"{k[p]:g}" for p in ("p50_ms", "p95_ms", "p99_ms")),
                f"{r['error_rate']:.2%}",
                r["dropped_iterations"],
                "yes" if r["held"] else "no",
            ]
        )
    head = ["Payments/s", "Create p50 / p95 / p99 ms", "Capture p50 / p95 / p99 ms",
            "Errors", "Not sent in time", "Target met"]  # fmt: skip
    return _table(head, rows)


def _checks(doc: Doc) -> str:
    return "\n".join(
        f"- {'pass' if ok else '**FAIL**'}: {name}" for name, ok in doc["checks"].items()
    )


def describe(path: Path) -> str:
    doc: Doc = json.loads(path.read_text())
    out = [f"### {path.stem}", f"{_machine(doc)}. Script: `{doc['script']}`.", ""]
    if "rates" in doc:
        out.append(rates_table(doc))
        out.append(f"Target: {doc['settings']['target']}.")
    if "clients" in doc:
        s, c = doc["settings"], doc["clients"]
        out.append(
            f"{s['clients_at_once']:,} clients, {s['payments']:,} payments, "
            f"{c['requests_sent']:,} requests, **{doc['duplicate_charges']} duplicate charges**."
        )
    if "result" in doc:
        out.append("```json\n" + json.dumps(doc["result"], indent=1) + "\n```")
    if "checks" in doc:
        out.append(_checks(doc))
    if "reconciler" in doc:
        report = doc["reconciler"]["report"]
        out.append(
            f"\nReconciler: {report['payments_checked']:,} payments checked, "
            f"{report['mismatch_count']} mismatches."
        )
    return "\n".join(out) + "\n"


def replace_block(text: str, markers: tuple[str, str], block: str) -> str:
    begin, end = markers
    before, rest = text.split(begin, 1)
    _, after = rest.split(end, 1)
    return f"{before}{begin}\n{block}{end}{after}"


def main(argv: list[str]) -> int:
    if argv[:1] in (["--write"], ["--check"]):
        from load.readme_block import live_block, readme_block

        target = ROOT / argv[1]
        have = target.read_text(encoding="utf-8")
        want = replace_block(have, RESULTS, readme_block())
        want = replace_block(want, LIVE, live_block())
        if argv[0] == "--write":
            target.write_text(want, encoding="utf-8")
        elif have != want:
            print(f"{argv[1]}: a results block is out of date; run `make results`")
            return 1
        return 0
    for name in argv:
        print(describe(Path(name)))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
