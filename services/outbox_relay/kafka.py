"""aiokafka producer with the delivery guarantees the spec asks for."""

from __future__ import annotations

import asyncio

from aiokafka import AIOKafkaProducer


class KafkaPublisher:
    """``acks=all`` and an idempotent producer: a broker retry cannot duplicate or reorder
    messages inside one producer session."""

    def __init__(self, bootstrap: str) -> None:
        self._producer = AIOKafkaProducer(
            bootstrap_servers=bootstrap, acks="all", enable_idempotence=True, linger_ms=5
        )

    async def start(self) -> None:
        await self._producer.start()

    async def stop(self) -> None:
        await self._producer.stop()

    async def publish_batch(self, topic: str, messages: list[tuple[bytes, bytes]]) -> None:
        futures = [await self._producer.send(topic, value=v, key=k) for k, v in messages]
        await asyncio.gather(*futures)
