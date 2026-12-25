"""``python -m services.outbox_relay``: run the relay until SIGTERM."""

from __future__ import annotations

import asyncio
import signal

from libs.common.config import get_settings
from libs.common.db import make_engine, make_session_factory
from libs.common.logging import configure_logging, get_logger
from services.outbox_relay.kafka import KafkaPublisher
from services.outbox_relay.relay import run_relay


async def main() -> None:
    settings = get_settings()
    configure_logging("outbox-relay", settings.log_level)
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
    await stop.wait()
    log.info("relay_stopping")
    try:
        await asyncio.wait_for(task, timeout=20)  # finish the in-flight batch
    except TimeoutError:
        task.cancel()
    await publisher.stop()
    await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
