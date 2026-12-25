# Ledgerpay

A payment gateway backend with a double-entry ledger: idempotent writes, a ledger the database
refuses to unbalance, an outbox feeding signed webhooks, built to show with measured numbers
that money is not lost, duplicated or double-charged.

**Status: foundation only.** Services arrive in later pull requests, and the results table
and diagram arrive with the proof thread. No performance numbers are claimed yet.

Start with [`docs/learn/README.md`](docs/learn/README.md). The build spec is the source of
truth for scope.

## Quick start

```bash
make install     # Python 3.12 virtualenv with dev dependencies
make up          # Postgres, Kafka (KRaft), Redis, Prometheus, Grafana; migrate; seed
make test
```
