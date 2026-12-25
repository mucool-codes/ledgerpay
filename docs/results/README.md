# Result files

Each file is written by a script and holds its date, machine, settings and code version. Nothing here is
typed by hand, except the `note` that says what a run was for.

| File | Made by | What it shows |
| --- | --- | --- |
| `load-before.json` | `load/run.py rates` | Unchanged code: 4 fixed rates, 60 seconds each |
| `load-after-waste.json` | same | Less work per request, still one API process |
| `load-after-workers.json` | same | The final code with two API processes |
| `load-after-sampling.json` | same | The same, recording 1% of traces, as production does |
| `load-after-sampling-repeat.json` | same | 40 payments/s again, to be sure, and 50, which missed the target |
| `retry-storm-before.json` | `load/run.py storm` | 10,000 clients at once. **Failed**: 1,078 payments for 1,000 keys |
| `retry-storm-lock-fix-only.json` | same | Correct after the first half of the fix, but slow |
| `retry-storm.json` | same | Correct and faster, after the whole fix |
| `chaos-kill-*.json` | `make chaos` | Three `SIGKILL`s for each of the relay, the dispatcher and the API |
| `merchant-outage.json` | `make chaos-outage`, on GitHub Actions | The merchant down for 10 minutes, with the real retry waits |
| `idle-production.json` | `load/idle_production.sh` | Processor use of the production setup with no traffic |
| `live-load.json` | `load/live.py`, from a laptop | The deployed system on AWS: 3 fixed rates, 60 seconds each |
| `live-cpu.json` | same | Processor use of the AWS server and database during that run |
| `live-reconciliation.json` | same | The ledger check on AWS afterwards |
| `trace-one-payment.txt` | `scripts/show_trace.py` | One payment from the API to the webhook |

[`stage-checks.md`](stage-checks.md) lists every check in the build spec and what proves it.

**About the `commit` field.** These runs were made on a working branch. Pull requests here are squashed
into one commit, so some of those ids are not in the history of `main`. The `note` says which code it was.

The `live-*.json` files say `uncommitted_changes: true` because of two Terraform lock files on that
computer. The project code was unchanged.

Print any file as a table: `.venv/bin/python -m load.summary docs/results/load-before.json`
