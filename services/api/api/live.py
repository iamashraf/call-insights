"""Fan-out of events to the connected browsers."""

import asyncio
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

MAX_CLIENTS = 20
QUEUE_SIZE = 500

# None tells a client's sender to close the socket.
Queue = asyncio.Queue[dict[str, Any] | None]


class Hub:
    def __init__(self) -> None:
        self.queues: set[Queue] = set()

    def full(self) -> bool:
        return len(self.queues) >= MAX_CLIENTS

    @contextmanager
    def subscribe(self) -> Iterator[Queue]:
        queue: Queue = asyncio.Queue(QUEUE_SIZE)
        self.queues.add(queue)
        try:
            yield queue
        finally:
            self.queues.discard(queue)

    def publish(self, event: dict[str, Any]) -> None:
        for queue in list(self.queues):
            if queue.full():
                # A client this far behind is dropped; it reconnects and refetches.
                self.queues.discard(queue)
                queue.get_nowait()
                queue.put_nowait(None)
            else:
                queue.put_nowait(event)
