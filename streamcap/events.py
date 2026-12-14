"""Fan-out of state changes to the open browser tabs."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from contextlib import contextmanager

Event = tuple[str, object]


class Events:
    def __init__(self, backlog: int = 256) -> None:
        self._backlog = backlog
        self._subscribers: set[asyncio.Queue[Event | None]] = set()

    def publish(self, kind: str, data: object = None) -> None:
        for queue in tuple(self._subscribers):
            try:
                queue.put_nowait((kind, data))
            except asyncio.QueueFull:
                # A tab that cannot keep up is cut loose; it reconnects and
                # starts again from a fresh snapshot.
                self._subscribers.discard(queue)
                _force(queue, None)

    @contextmanager
    def subscribe(self) -> Iterator[asyncio.Queue[Event | None]]:
        """Yields a queue of events. ``None`` means "you fell behind, reconnect"."""
        queue: asyncio.Queue[Event | None] = asyncio.Queue(self._backlog)
        self._subscribers.add(queue)
        try:
            yield queue
        finally:
            self._subscribers.discard(queue)

    def close(self) -> None:
        for queue in tuple(self._subscribers):
            _force(queue, None)
        self._subscribers.clear()


def _force(queue: asyncio.Queue, item: object) -> None:
    while True:
        try:
            queue.put_nowait(item)
            return
        except asyncio.QueueFull:
            queue.get_nowait()
