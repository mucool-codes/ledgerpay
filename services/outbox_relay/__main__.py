"""``python -m services.outbox_relay``: run the relay until SIGTERM."""

from __future__ import annotations

import asyncio
import signal

from libs.common.config import get_settings
from libs.common.db import make_engine, make_session_factory
from libs.common.logging import configure_logging, get_logger
from libs.common.telemetry.metrics import serve_metrics
from libs.common.telemetry.samplers import ConsumerLagSampler, every
from libs.common.telemetry.tracing import configure_tracing, shutdown_tracing
from libs.events import topics
from services.outbox_relay.kafka import KafkaPublisher
from services.outbox_relay.relay import run_relay

# The dispatcher's default group. The relay measures its lag (see telemetry/samplers.py).
CONSUMER_GROUP = "webhook-dispatcher"


async def main() -> None:
    settings = get_settings()
    configure_logging("outbox-relay", settings.log_level)
    configure_tracing("outbox-relay", settings.trace_export, settings.trace_sample_ratio)
    serve_metrics(settings.metrics_port)
    log = get_logger("outbox_relay")
    engine = make_engine()
    publisher = KafkaPublisher(settings.kafka_bootstrap)
    await publisher.start()
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)
    log.info("relay_started")
    task = asyncio.create_task(run_relay(make_session_factory(engine), publisher, stop))
    lag = ConsumerLagSampler(
        settings.kafka_bootstrap,
        [
            (CONSUMER_GROUP, topics.PAYMENTS_EVENTS),
            (f"{CONSUMER_GROUP}-retry", topics.WEBHOOKS_RETRY),
        ],
    )
    sampling = asyncio.create_task(every(5, lag.sample))
    await stop.wait()
    log.info("relay_stopping")
    try:
        await asyncio.wait_for(task, timeout=20)  # finish the in-flight batch
    except TimeoutError:
        task.cancel()
    sampling.cancel()
    await asyncio.gather(sampling, return_exceptions=True)
    await lag.close()
    await publisher.stop()
    await engine.dispose()
    shutdown_tracing()


if __name__ == "__main__":
    asyncio.run(main())
