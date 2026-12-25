# ADR 002: One EC2 host with Kafka and Redis in containers, RDS for Postgres

Status: accepted (cloud thread). Context: the spec's student-budget AWS section.

## Context

Ledgerpay needs PostgreSQL, Kafka, Redis and five small services running somewhere public so a
smoke test, a load test and a demo can hit a real URL. The budget is small and the environment
must be destroyable and rebuildable in minutes.

## Options considered

| Option | Rough shape | Why not (or why) |
| --- | --- | --- |
| MSK (managed Kafka) + ElastiCache (managed Redis) + ECS | what a production system would use | Both managed services bill by the hour whether or not anything is running, and are sized for real traffic, not a demo. Rejected for cost, not for quality. |
| Everything in containers on one EC2 host, including Postgres | cheapest | The ledger is the one component where losing data is unacceptable. A managed database brings backups and encryption at rest for little extra money, and shows the usual production split. |
| **One EC2 host (Kafka, Redis and services in containers) + RDS PostgreSQL** | chosen | Cheap, familiar, and the database is still managed. |
| EKS / ECS Fargate | | Listed as optional stretch work in the spec. Control-plane or per-task cost, and much more to explain. |

## Decision

- One `c7i-flex.large` (4 GiB RAM, x86_64; first `t3.medium`, see
  [ADR 013](013-server-type-without-cpu-credits.md)) host running Docker Compose: the five services, Kafka
  (KRaft, heap capped at 512 MB), Redis, and optionally Prometheus and Grafana.
- `db.t4g.micro` RDS PostgreSQL 16, single AZ, in private subnets that have no route to the
  internet. Only the app host's security group can reach port 5432.
- No NAT gateway (it is billed hourly and nothing private needs to call out).
- No SSH. Access and deploys go through SSM Run Command; the host has no inbound port but 80.
- x86_64 so that the image GitHub's normal runners build is the image the host runs, without
  emulation. Graviton (`t4g`) instances are cheaper per hour but need arm64 builds.
- The API is served over plain HTTP on the host's Elastic IP. There is no domain or
  certificate, which is acceptable only because the system handles mock data (spec rule 6).
  A real deployment puts a load balancer with TLS in front.

## Consequences

- Kafka, Redis and the services share one machine and one failure domain. A host failure is an
  outage; there is no high availability. Said plainly in the README, not hidden.
- RDS is single AZ with 1 day of backups and no final snapshot, so `make destroy` loses the
  data. Fine for a demo; wrong for real money.
- The deploy path (S3 bundle + SSM command) is custom but small, and needs no inbound access.
- Moving to MSK / ElastiCache later means changing two environment variables
  (`LEDGERPAY_KAFKA_BOOTSTRAP`, `LEDGERPAY_REDIS_URL`) and deleting two containers.
