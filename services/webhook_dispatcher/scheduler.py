"""In-memory delay queue for the retry topic, with safe Kafka offset commits.

A retry message must not be processed before its ``next_attempt_at``, but a partition mixes
10-second and 6-hour waits, so blocking on the head message would hold back due messages. We
read ahead, keep messages in a heap ordered by due time, and commit an offset only up to the
lowest message not finished yet. After a crash everything after that offset is read again,
and the delivery log makes the repeat harmless.
"""

from __future__ import annotations

import heapq
import itertools
from dataclasses import dataclass, field

Partition = tuple[str, int]  # (topic, partition)


@dataclass(order=True)
class _Item[T]:
    due: float
    tie: int
    partition: Partition = field(compare=False)
    offset: int = field(compare=False)
    payload: T = field(compare=False)


class DelayQueue[T]:
    def __init__(self) -> None:
        self._heap: list[_Item[T]] = []
        self._tie = itertools.count()
        self._outstanding: dict[Partition, set[int]] = {}
        self._next_offset: dict[Partition, int] = {}

    def __len__(self) -> int:
        return sum(len(s) for s in self._outstanding.values())

    def add(self, partition: Partition, offset: int, due: float, payload: T) -> None:
        heapq.heappush(self._heap, _Item(due, next(self._tie), partition, offset, payload))
        self._outstanding.setdefault(partition, set()).add(offset)
        self._next_offset[partition] = max(self._next_offset.get(partition, 0), offset + 1)

    def skip(self, partition: Partition, offset: int) -> None:
        """A message that needs no work (unparseable): it is read but never outstanding."""
        self._outstanding.setdefault(partition, set())
        self._next_offset[partition] = max(self._next_offset.get(partition, 0), offset + 1)

    def pop_due(self, now: float) -> list[_Item[T]]:
        out = []
        while self._heap and self._heap[0].due <= now:
            out.append(heapq.heappop(self._heap))
        return out

    def seconds_until_next(self, now: float) -> float | None:
        return max(0.0, self._heap[0].due - now) if self._heap else None

    def done(self, item: _Item[T]) -> None:
        self._outstanding[item.partition].discard(item.offset)

    def commit_positions(self) -> dict[Partition, int]:
        """Offset to commit per partition: the lowest unfinished message, or one past the last
        message read when everything read is finished (Kafka commits "next offset to read")."""
        positions = {}
        for partition, pending in self._outstanding.items():
            positions[partition] = min(pending) if pending else self._next_offset[partition]
        return positions
