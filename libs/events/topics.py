"""Kafka topic names, keys and partition counts (see the spec's topic table)."""

PAYMENTS_EVENTS = "payments.events.v1"  # key: payment_id, 6 partitions
WEBHOOKS_RETRY = "webhooks.retry.v1"  # key: event_id, 3 partitions
WEBHOOKS_DLQ = "webhooks.dlq.v1"  # key: event_id, 1 partition

TOPICS: dict[str, int] = {PAYMENTS_EVENTS: 6, WEBHOOKS_RETRY: 3, WEBHOOKS_DLQ: 1}
