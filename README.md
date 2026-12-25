# Ledgerpay

A payment gateway backend: a payments API, a double-entry ledger, and signed webhooks through Kafka.
It is built to show that money is never lost, duplicated or charged twice, even under retries, races and crashes.
Every number below comes from a script in this repository and a result file you can open.

## Measured results

<!-- results:begin (make results) -->
| What was tested | Result | File |
| --- | --- | --- |
| 10,000 clients at once, sending 1,000 payments 10 times each and retrying (182,969 requests) | **0 duplicate charges**; 1,000 payments captured once each | [`retry-storm.json`](docs/results/retry-storm.json) |
| The same test before a bug it found was fixed ([journal 09b](docs/learn/journal/09-idempotency-under-overload.md)) | 1,078 payments, though only 1,000 were asked for; the extra ones were authorized, not charged: 0 charged twice | [`retry-storm-before.json`](docs/results/retry-storm-before.json) |
| Highest rate held with p99 under 250 ms | **40 payments/s** (80 requests/s) for 60 s, recording 1% of traces as production does. p50 / p95 / p99 in ms: create 24 / 81 / 143, capture 27 / 92 / 141. 0.00% errors. Recording every trace: 20 payments/s | [`load-after-sampling.json`](docs/results/load-after-sampling.json), [`load-after-workers.json`](docs/results/load-after-workers.json) |
| Outbox relay killed 3 times (`SIGKILL`) during 300 payments | **0 of 1100 events lost, 0 payments charged twice** | [`chaos-kill-outbox-relay.json`](docs/results/chaos-kill-outbox-relay.json) |
| Webhook dispatcher killed 3 times (`SIGKILL`) during 301 payments | **0 of 1105 events lost, 0 payments charged twice** | [`chaos-kill-webhook-dispatcher.json`](docs/results/chaos-kill-webhook-dispatcher.json) |
| Payments API killed 3 times (`SIGKILL`) during 247 payments | **0 of 907 events lost, 0 payments charged twice** | [`chaos-kill-payments-api.json`](docs/results/chaos-kill-payments-api.json) |
| Merchant's server down for 10 minutes, real retry waits | **0 of 1105 events lost**; the last one arrived 35.6 minutes after it came back | [`merchant-outage.json`](docs/results/merchant-outage.json) |
| Ledger against payments and the bank's file, after each of these 10 runs | **0 mismatches** | the `reconciler` part of each file |

Measured on 2026-12-25 on a cloud development container (virtual machine) with 4 vCPUs (Intel(R) Xeon(R) Processor @ 2.30GHz) and 15.7 GiB of memory. Every service, the databases and the load generator shared that one machine. The merchant outage ran on a GitHub Actions runner.

| Capture p99 in ms, at | 10 payments/s | 20 payments/s | 30 payments/s | 40 payments/s | Highest held | File |
| --- | --- | --- | --- | --- | --- | --- |
| Before | 84 | 413 (missed) | 14,929 (missed) | 30,001 (missed) | 10 | [`load-before.json`](docs/results/load-before.json) |
| Less work per request, 1 process | 57 | 158 | 2,494 (missed) | 21,464 (missed) | 20 | [`load-after-waste.json`](docs/results/load-after-waste.json) |
| The same, with 2 processes | 78 | 116 | 270 (missed) | 2,055 (missed) | 20 | [`load-after-workers.json`](docs/results/load-after-workers.json) |
| The same, recording 1% of traces (a trade, not a fix) | 49 | 82 | 122 | 141 | 40 | [`load-after-sampling.json`](docs/results/load-after-sampling.json) |

Target, chosen before measuring: p99 under 250 ms for create and for capture, errors under 0.1%, no dropped iterations.
<!-- results:end -->

**The bottleneck was the payments API, not the database.** One Python process can use only one
processor core, and it was full while PostgreSQL waited for it. Two things were changed: work that
helped nobody was removed from every request, and the API can now run as several processes
([journal 09a](docs/learn/journal/09-api-worker-and-pool-fixes.md),
[ADR 014](docs/adr/014-worker-processes-and-idle-connection-checks.md)). Recording only 1% of traces
helps as much again, but that is a trade, so it has its own row. How it was found, including
two wrong guesses, is in [journal 09](docs/learn/journal/09-load-and-chaos-tests.md).

### On AWS

Deployed once, on 2026-12-25, [by a merge to `main`](https://github.com/mucool-codes/ledgerpay/actions/runs/51775723308),
measured, then deleted. One c7i-flex.large server and one db.t4g.micro database in Mumbai.

**These are one-minute runs, sent from a laptop over the internet.** Each rate ran once, for 60 seconds, and the
times include the network. They show that the deployed system works and meets the target at these rates. They do
not show how it behaves over hours, or how much it can take.

<!-- live-results:begin (make results) -->
| Payments/s | Create p50 / p95 / p99 in ms | Capture p50 / p95 / p99 in ms | Errors | Target met |
| --- | --- | --- | --- | --- |
| 5 | 60 / 69 / 129 | 65 / 80 / 173 | 0.00% | yes |
| 10 | 59 / 86 / 247 | 65 / 89 / 150 | 0.00% | yes |
| 20 | 60 / 111 / 169 | 67 / 111 / 175 | 0.00% | yes |

Highest processor use during the run: server 45%, database 18%. The ledger check afterwards found **0 mismatches in 2,457 payments**.

Files: [`live-load.json`](docs/results/live-load.json), [`live-cpu.json`](docs/results/live-cpu.json), [`live-reconciliation.json`](docs/results/live-reconciliation.json).
<!-- live-results:end -->

At 10 payments/s, create met the 250 ms target only narrowly, so another run could miss it. 20 was the highest
rate tried, not the limit. Do not compare this table with the one above: the machine, the distance and the
rates are different.

Which checks of the build spec are proven, and by what, is listed in
[`stage-checks.md`](docs/results/stage-checks.md).

## How it works

```mermaid
flowchart LR
  shop[Merchant app] -->|"REST, Idempotency-Key"| api[payments-api]
  api -->|"one transaction: payment, ledger, outbox"| db[(PostgreSQL)]
  api -->|"rate limits, key cache"| redis[(Redis)]
  api <-->|authorize, report| bank[mock-acquirer<br/>the simulated bank]
  db --> relay[outbox-relay]
  relay -->|payments.events.v1| kafka[[Kafka]]
  kafka --> hook[webhook-dispatcher]
  hook -->|"signed webhook, at least once"| server[Merchant server]
  hook <-->|"retry and dead-letter topics"| kafka
  db --> rec[reconciler]
  bank -->|settlement file| rec
```

Only `payments-api` writes money. It saves the payment, the ledger entries and the event in one
database transaction, so they exist together or not at all. The database itself refuses a ledger
transaction that does not balance. Everything after that can crash and catch up.

The bank is simulated. No real money or card data is ever handled.

## Run it

You need Docker, Python 3.12 and `make`.

```bash
make install        # Python environment for the tests
make up             # build and start everything, with two test merchants
make test           # unit, property and integration tests
make load           # load test at fixed rates, then 10,000 retrying clients (about 10 minutes)
make chaos          # kill the relay, the dispatcher and the API while payments run (about 4 minutes)
make chaos-outage   # merchant down for 10 minutes with the real retry waits (about 50 minutes)
make down
```

| Address | What |
| --- | --- |
| http://localhost:8000/docs | The API, with a form for every endpoint |
| http://localhost:3000 | Grafana dashboard |
| http://localhost:9090 | Prometheus |

`make load` and `make chaos` save their results in `docs/results/` and fail if a money check fails.
`make results` rebuilds the tables above from those files.

### Make a payment

These keys are public test values that exist only on your machine.

```bash
KEY=lp_test_dev_merchant_a_key
curl -s localhost:8000/v1/payments -H "Authorization: Bearer $KEY" \
  -H "Idempotency-Key: order-1" -H "Content-Type: application/json" -d '{"amount": 50000}'
# Run it again: the same payment comes back, and nothing is charged twice.
```

## Receive a webhook

Each webhook is signed. Check the signature against the raw body before you trust it:

```python
import hashlib, hmac, time


def verify(secret: str, body: bytes, header: str, tolerance: int = 300) -> bool:
    """header is the Ledgerpay-Signature header: t=<unix time>,v1=<hex>"""
    parts = dict(p.split("=", 1) for p in header.split(","))
    t, given = int(parts["t"]), parts["v1"]
    if abs(time.time() - t) > tolerance:
        return False  # too old: possibly a recorded request sent again
    expected = hmac.new(secret.encode(), f"{t}.".encode() + body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, given)
```

Two things a receiver must handle:

- **The same event can arrive twice.** Remember each `event_id` and ignore repeats.
- **Events can arrive out of order.** One payment's events normally arrive in order, but while one
  is waiting for a retry, later ones are not held back. Sort by `occurred_at`.

More in [`docs/webhooks.md`](docs/webhooks.md).

## Deploy to AWS

The Terraform code creates one server and one small database. The steps and the cost are in
[`infra/terraform/README.md`](infra/terraform/README.md). `python -m load.live --help` measures the
deployed system.

**Run `make destroy` whenever you are not showing it.** The server and database cost money every hour
they exist.

## Learn the project

- [`docs/learn/README.md`](docs/learn/README.md): where to start and in which order to read
- [`docs/learn/interview-prep.md`](docs/learn/interview-prep.md): pitches, resume lines with proof, 25 questions
- [`docs/adr/`](docs/adr/): each decision, with the options that were rejected
- [`docs/ledger.md`](docs/ledger.md) and [`docs/security.md`](docs/security.md): posting rules and threat model

## Known limits

- One database, one server and one Kafka broker. That is a cost decision, not a design for real traffic
  ([ADR 002](docs/adr/002-single-ec2-host-and-managed-postgres.md)).
- A slow merchant can delay webhooks for other payments on the same Kafka partition
  ([ADR 006](docs/adr/006-webhook-retry-design.md)).
- There are no payouts to merchants. The spec lists them as optional.
