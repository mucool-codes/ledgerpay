"""``python -m services.webhook_dispatcher``: run both consumers until SIGTERM."""

from __future__ import annotations

import asyncio
import signal

import httpx

from libs.common.db import make_engine, make_session_factory
from libs.common.logging import configure_logging, get_logger
from services.webhook_dispatcher.config import get_dispatcher_settings
from services.webhook_dispatcher.deliver import Deliverer
from services.webhook_dispatcher.runner import KafkaProducer, run_main_consumer, run_retry_consumer


async def main() -> None:
    cfg = get_dispatcher_settings()
    configure_logging("webhook-dispatcher", cfg.log_level)
    log = get_logger("webhook_dispatcher")
    engine = make_engine()
    producer = KafkaProducer(cfg.kafka_bootstrap)
    await producer.start()
    # follow_redirects stays off: a merchant URL must not bounce us to another host.
    async with httpx.AsyncClient(follow_redirects=False) as http:
        deliverer = Deliverer(
            make_session_factory(engine),
            http,
            producer,
            cfg.secrets_key,
            delays=cfg.retry_delays,
            max_attempts=cfg.webhook_max_attempts,
            timeout=cfg.webhook_timeout_seconds,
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
        await stop.wait()
        log.info("dispatcher_stopping")
        done, pending = await asyncio.wait(tasks, timeout=20)  # finish in-flight work
        for t in pending:
            t.cancel()
    await producer.stop()
    await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
