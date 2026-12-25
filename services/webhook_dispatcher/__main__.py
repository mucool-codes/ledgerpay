"""``python -m services.webhook_dispatcher``: run both consumers until SIGTERM."""

from __future__ import annotations

import asyncio
import signal
from functools import partial

from libs.common.db import make_engine, make_session_factory
from libs.common.logging import configure_logging, get_logger
from libs.common.netguard import check_webhook_url
from libs.common.telemetry.db import trace_engine
from libs.common.telemetry.http import TracedClient
from libs.common.telemetry.metrics import serve_metrics
from libs.common.telemetry.tracing import configure_tracing, shutdown_tracing
from services.webhook_dispatcher.config import get_dispatcher_settings
from services.webhook_dispatcher.deliver import Deliverer
from services.webhook_dispatcher.runner import (
    KafkaProducer,
    run_main_consumer,
    run_retry_consumer,
    run_until_stopped,
)


async def main() -> None:
    cfg = get_dispatcher_settings()
    configure_logging("webhook-dispatcher", cfg.log_level)
    configure_tracing("webhook-dispatcher", cfg.trace_export, cfg.trace_sample_ratio)
    serve_metrics(cfg.metrics_port)
    log = get_logger("webhook_dispatcher")
    engine = make_engine()
    trace_engine(engine)
    producer = KafkaProducer(cfg.kafka_bootstrap)
    await producer.start()
    # No redirects (the target would be unchecked) and no proxy from the environment (it would
    # do its own DNS lookup and bypass the checked address). See safe_http.py.
    async with TracedClient(peer="merchant", follow_redirects=False, trust_env=False) as http:
        deliverer = Deliverer(
            make_session_factory(engine),
            http,
            producer,
            cfg.secrets_key,
            delays=cfg.retry_delays,
            max_attempts=cfg.webhook_max_attempts,
            timeout=cfg.webhook_timeout_seconds,
            check_url=partial(check_webhook_url, allow_private=cfg.allow_private_webhook_urls),
        )
        stop = asyncio.Event()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(sig, stop.set)
        tasks = [
            asyncio.create_task(
                run_main_consumer(deliverer, cfg.kafka_bootstrap, cfg.webhook_consumer_group, stop)
            ),
            asyncio.create_task(
                run_retry_consumer(deliverer, cfg.kafka_bootstrap, cfg.webhook_consumer_group, stop)
            ),
        ]
        log.info("dispatcher_started")
        try:
            await run_until_stopped(tasks, stop)
        finally:
            log.info("dispatcher_stopped")
            await producer.stop()
            await engine.dispose()
            shutdown_tracing()


if __name__ == "__main__":
    asyncio.run(main())
