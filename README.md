# Ledgerpay

A payment gateway backend: a payments API, a double-entry ledger, and signed webhooks through Kafka.
It is built to show that money is never lost, duplicated or charged twice, even under retries, races and crashes.
Every number below comes from a script in this repository and a result file you can open.

## Measured results

<!-- results:begin (make results) -->
<!-- results:end -->

**The bottleneck was the payments API, not the database.** One Python process can use only one
processor core, and it was full while PostgreSQL waited for it. Two things were changed: work that
helped nobody was removed from every request, and the API can now run as several processes
([journal 09a](docs/learn/journal/09-api-worker-and-pool-fixes.md),
[ADR 014](docs/adr/014-worker-processes-and-idle-connection-checks.md)). Recording only 1% of traces
helps as much again, but that is a trade, so it has its own row. How it was found, including
two wrong guesses, is in [journal 09](docs/learn/journal/09-load-and-chaos-tests.md).

**Not measured yet:** the AWS environment is written and checked, but not deployed. Which checks of
the build spec are proven, and by what, is listed in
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
